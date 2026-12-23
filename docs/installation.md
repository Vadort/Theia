# Theia — installation et exploitation

Ce guide décrit l'installation et l'exploitation de Theia **sur un serveur unique avec Docker Compose**. C'est
le mode utilisé en production aujourd'hui, et celui que prend en charge `scripts/install.sh`. Pour un cluster
Docker Swarm (plusieurs nœuds, secrets Swarm, Traefik), voir [deployment.md](deployment.md). Rôle détaillé de chaque service :
[services.md](services.md). Le détail fonctionnel
de chaque domaine est dans les guides thématiques ([API et recherche](api.md), [droits](access-control.md),
[traitement des médias](media-processing.md), [ingest et stockages](ingest.md), [logs et supervision](observability.md),
[configuration](configuration.md)) : ce guide y renvoie au lieu de le recopier.

Sommaire : [Prérequis](#1-prérequis) · [Architecture](#2-architecture-et-services) ·
[Installation](#3-installation) · [Configuration](#4-configuration) · [Premier démarrage](#5-premier-démarrage) ·
[Annuaire AD/LDAP](#51-annuaire-adldap-facultatif) ·
[Commandes](#6-lancement-arrêt-et-commandes-utiles) · [Stockages](#7-stockages-smb--nfs-et-stockages-ply) ·
[Indexation et watch folders](#8-indexation-recherche-et-watch-folders) · [Jobs et transcodage](#9-jobs-et-transcodage) ·
[Ingest SRT](#10-ingest-srt) · [Ingest MXL](#10-bis-ingest-mxl-activé-par-défaut-bêta) · [Send to](#11-envoi-vers-une-destination-send-to) ·
[Logs et supervision](#12-logs-et-supervision-installés-par-défaut) · [Mises à jour](#13-mises-à-jour-et-retour-arrière) ·
[Sauvegardes](#14-sauvegarde-et-restauration) · [Secrets](#15-secrets) · [Dépannage](#16-dépannage) ·
[Points manuels](#17-récapitulatif-des-points-à-configurer-à-la-main)

---

## 1. Prérequis

| Élément | Exigence | Pourquoi |
|---|---|---|
| Système | Linux x86-64 (testé : Ubuntu 24.04) | montages SMB/NFS, propagation des montages |
| Docker Engine | **≥ 26** (testé : 29.1) | montage d'un sous-dossier de volume dans les conteneurs FFmpeg |
| Docker Compose | plugin v2 **≥ 2.24.4** | balise `!override` de `docker-compose.override.yml` |
| Outils hôte | `openssl`, `curl`, `awk`, `ss`, `findmnt` (paquets de base) | script d'installation |
| Modules noyau | `cifs` et `nfs` (Ubuntu : `linux-modules-extra-$(uname -r)` si absents) | stockages SMB / NFS |
| Montages | point de montage contenant `STORAGE_HOST_ROOT` en propagation **shared** (défaut systemd) | les montages faits par storage-mounter sont vus par les autres services |
| Ressources | 4 CPU, 8 Go de RAM, disque 30 Go **plus** les médias (minimum testé : 4 vCPU / 7,6 Go / 25 Go, tendu) ; avec MXL (par défaut) : 10 Go libres pour la première construction | Elasticsearch, FFmpeg, image MXL |
| Réseau | port TCP de l'interface (défaut 8000) ouvert sur le réseau local ; UDP SRT seulement si l'ingest réseau est voulu ; sortant vers les contrôleurs de domaine (636 LDAPS ou 389 StartTLS) si l'annuaire AD/LDAP est utilisé | — |

Le script lance au démarrage ces vérifications (`scripts/install.sh --check`, sans rien modifier). Il contrôle
aussi l'espace libre, Elasticsearch posant deux seuils sur le remplissage du disque :

- **90 %** : il n'alloue plus de nouveaux index (les logs du lendemain, par exemple) ;
- **95 %** : il passe ses index **en lecture seule** (recherche et logs bloqués).

La construction de l'image du transcoder demande environ 1 Go temporaire. Celle de l'image d'ingest MXL (activée
par défaut) demande ~6 Go temporaires et 20 à 40 min la première fois : sous 10 Go libres (`MXL_MIN_FREE_GB`), le
script n'active pas MXL pour cette exécution (§ 10 bis). Prévoir de la marge. Sur une VM Ubuntu installée avec LVM,
vérifier que `/` utilise tout le disque (`sudo vgs` : colonne VFree ; sinon `sudo lvextend -r -l +100%FREE
/dev/ubuntu-vg/ubuntu-lv`, sans arrêt).

Ubuntu, installation de Docker (manuelle, hors script) : https://docs.docker.com/engine/install/ubuntu/, puis
`sudo usermod -aG docker $USER` et reconnexion.

## 2. Architecture et services

```
navigateur ──HTTP :8000──▶ api (FastAPI + interface web, migrations au démarrage)
                             │            │             │
                         PostgreSQL     Redis        MinIO (S3)        Elasticsearch
                       (vérité : assets, (files de    (originaux,       (index de recherche,
                        droits, jobs)    tâches,       vignettes,        reconstructible ;
                                         places FFmpeg) proxys, pivots)   médias seulement)
                             ▲            ▲             ▲                  ▲
   indexer (ffprobe, scans des stockages, surveillance)  search-sync (PostgreSQL → ES)
   transcoder (vignettes, proxys H.264, pivots, envois Send to) ──▶ ffmpeg-launcher ──socket──▶ conteneurs FFmpeg
   ingest (réception SRT en UDP ; flux MXL en mémoire partagée)        (un par job, 12 au plus, supprimés à la fin)
   storage-mounter (montages SMB/NFS sous STORAGE_HOST_ROOT, seul service privilégié)
   api et indexer ──LDAPS/StartTLS──▶ annuaire AD/LDAP (facultatif : connexion et synchronisation des comptes)
```

| Service | Image (cible du Dockerfile) | Rôle | Port publié | Données |
|---|---|---|---|---|
| `postgres` | postgres:18-alpine | base, **source de vérité** | aucun | volume `mam_pgdata` |
| `redis` | valkey/valkey:9-alpine (Valkey, compatible Redis) | files de tâches (AOF), places FFmpeg, cache | aucun | `mam_redisdata` |
| `minio` | Chainguard MinIO | stockage objet S3 : originaux importés et dérivés | console 9001 (127.0.0.1) | `mam_miniodata`, ou le dossier `MINIO_DATA_DIR` (disque séparé) |
| `elasticsearch` | elasticsearch 8.19.27 | recherche (index reconstructible) | aucun | `mam_esdata` |
| `api` | `runtime` | API, interface web, `alembic upgrade head` au démarrage ; vérifie le mot de passe des comptes de l'annuaire | **8000** | — |
| `indexer` | `media` | ffprobe, scans et surveillance des stockages, rattrapage, synchronisation AD/LDAP | aucun | — |
| `search-sync` | `runtime` | outbox PostgreSQL → Elasticsearch | aucun | — |
| `guardian` | `runtime` | prévient quand Theia ne répond plus ; relit les originaux pour repérer un fichier abîmé ou disparu | aucun | `guardiandata` (copie des réglages) |
| `transcoder` | `media` | jobs vignette / proxy / pivot, envois Send to | aucun | `mam-ffmpeg-work` |
| `ffmpeg-launcher` | `runtime` | seul accès au socket Docker ; crée les conteneurs FFmpeg | aucun | — |
| `ingest` | `media-mxl` avec MXL (défaut), sinon `media` | réception SRT, enregistrement des flux MXL | UDP 9000-9003 (127.0.0.1 par défaut) | `mam_ingestwork` |
| `storage-mounter` | `mounter` | montages SMB/NFS (CAP_SYS_ADMIN) | aucun | `mountercreds` (identifiants SMB) |
| `loki`, `alloy` | par défaut (`docker-compose.logs.yml`) | logs : collecte (Alloy) et stockage (Loki), consultés dans Grafana | aucun | `lokidata`, `alloydata` |
| Grafana, Prometheus, exporters, Jaeger | par défaut (`docker-compose.monitoring.yml`) | supervision, logs, traces | 3000 (`CONSOLES_BIND`) | `prometheusdata`, `grafanadata`… |

Points structurants :

- **Le nom de projet Compose doit être `mam`.** Les noms de volumes `mam_ingestwork` et `mam-ffmpeg-work`, et
  l'image des jobs `mam-transcoder:latest`, sont fixes. Le script inscrit `COMPOSE_PROJECT_NAME=mam` dans
  `.env`.
- **Les fichiers de travail n'ont pas d'état local durable.** Les médias et dérivés vont dans MinIO (ou restent
  sur leur stockage SMB/NFS d'origine), les états dans PostgreSQL. Elasticsearch et Redis se reconstruisent ou
  se rattrapent depuis PostgreSQL.
- **Le conteneur FFmpeg d'un job n'a aucun réseau.** Il est non root, en lecture seule, et ne monte que le dossier
  de ce job.

## 3. Installation

### 3.1 Avec le script (recommandé)

```bash
git clone <URL_DU_DÉPÔT> /opt/mam && cd /opt/mam     # ou copie de l'archive du dépôt
scripts/install.sh --check                            # prérequis seulement, aucune modification
scripts/install.sh                                     # installation (questions éventuelles : --yes pour les éviter)
```

Options (validées ; aucune n'accepte de secret) :

| Option | Défaut | Effet (variable de `.env`) |
|---|---|---|
| `--api-bind ADRESSE` | `0.0.0.0` | adresse d'écoute de l'interface (`MAM_API_BIND`) ; `127.0.0.1` = poste local seulement |
| `--api-port PORT` | `8000` | port de l'interface (`MAM_API_PORT`) |
| `--grafana-user NOM` | `admin` (ou valeur de `.env`) | nom de l'administrateur Grafana ; demandé en interactif (`GRAFANA_ADMIN_USER`) |
| `--grafana-password-file FICHIER` | — | mot de passe administrateur Grafana lu dans ce fichier (exécution sans terminal) ; sinon saisie masquée et confirmée |
| `--reset-grafana-credentials` | — | Grafana déjà installé : remplace nom et mot de passe administrateur, après confirmation |
| `--traefik-user NOM` | `admin` (ou précédent) | production : utilisateur du tableau de bord Traefik ; demandé en interactif |
| `--traefik-password-file FICHIER` | — | production : mot de passe du tableau de bord Traefik lu dans ce fichier ; sinon saisie masquée et confirmée (sans terminal : aléatoire) |
| `--reset-traefik-credentials` | — | production déjà installée : remplace utilisateur et mot de passe du tableau de bord Traefik |
| `--consoles-bind ADRESSE` | `0.0.0.0` | écoute de Grafana (3000 : métriques, logs, traces), console authentifiée (`CONSOLES_BIND`) ; `127.0.0.1` = tunnel SSH |
| `--storage-root CHEMIN` | `/srv/mam/storages` | racine des montages SMB/NFS (`STORAGE_HOST_ROOT`) |
| `--env NOM` | `production` | environnement des logs (`MAM_ENV`) |
| `--ffmpeg-max N` | `4` (`12` avec plusieurs `--worker`) | conteneurs FFmpeg simultanés, 1 à 12 (`FFMPEG_MAX_CONTAINERS`) ; en Swarm, pour tout le cluster |
| `--ffmpeg-gpu-max N\|auto` | `auto` : 4 avec un GPU NVIDIA, 0 avec `--no-gpu` | conteneurs FFmpeg sur GPU (NVENC) **en plus** des places CPU, 0 à 8 (`FFMPEG_MAX_GPU_CONTAINERS`, par nœud FFmpeg). Toujours demandé au lancement. Les jobs NVENC (proxys, briques vidéo, proxy en direct) décodent, filtrent et encodent sur le GPU : ils prennent peu de CPU et n'occupent plus les places CPU. Un ingest en direct garde une place pendant toute la réception : compter une place par ingest simultané, plus celles des proxys |
| `--profile NOM` | — | réglages de capacité : `standard` (défauts ci-dessous) ou `station` (poste puissant, ex. 12 cœurs / 16 Go : API 4 processus, 5 conteneurs FFmpeg, Elasticsearch 1g, PostgreSQL 1g, MinIO 1g, API 2g) ; chaque option explicite l'emporte |
| `--api-workers N` | `2` | processus de l'API, 1 à 16 (`API_WORKERS`) ; sans `--api-memory`, limite mémoire de l'API = 512 Mo par processus (1 Go au moins) |
| `--api-memory TAILLE` | `1g` | limite mémoire de l'API (`API_MEMORY`), ex. `2g` |
| `--es-heap TAILLE` | `512m` | tas Java d'Elasticsearch (`ES_JAVA_OPTS`), ex. `4g` (31 Go au plus) ; limite du conteneur : max(2 × tas, tas + 1,5 Go) (`ES_MEMORY`) |
| `--pg-memory TAILLE` | `512m` | limite mémoire de PostgreSQL (`POSTGRES_MEMORY`) ; cache réglé en conséquence : `shared_buffers` = 1/4, `effective_cache_size` = 3/4 |
| `--minio-memory TAILLE` | `1g` | limite mémoire de MinIO (`MINIO_MEMORY`) |
| `--minio-dir CHEMIN` | détection | dossier de l'hôte pour les médias MinIO (`MINIO_DATA_DIR`), sur le nœud data. Sans cette option, le script cherche un **disque séparé** de celui de Docker et du système : un disque local (ext4, xfs, btrfs, f2fs), non amovible, avec au moins 50 Go libres. Il propose ensuite d'y mettre les médias, dans `<point de montage>/theia-minio`. Les médias existants sont copiés, MinIO étant arrêté pendant la copie, et l'ancien volume est conservé. `docker` : retour au volume Docker |
| `--minio-max-size TAILLE` | demandé | espace maximal des médias dans MinIO, ex. `500g` ou `2t` (`MINIO_MAX_SIZE`, `0` : sans limite). Demandé au lancement, avec comme proposition 90 % de l'espace libre du disque des médias. À la limite, les nouveaux dépôts et enregistrements d'ingest sont refusés avec un message clair, et une alerte Grafana se déclenche à 80 %. Voir docs/configuration.md |
| `--ffmpeg-memory TAILLE` | `768m` | mémoire de chaque conteneur FFmpeg (`FFMPEG_CONTAINER_MEMORY`) ; comptée dans le contrôle des limites mémoire cumulées |
| `--transcoder-cpus N` / `--transcoder-memory TAILLE` | défaut du service | transcoder (`TRANSCODER_CPUS`, `TRANSCODER_MEMORY`) |
| `--ingest-cpus N` / `--ingest-memory TAILLE` | défaut du service (1 CPU / 512m ; 4 CPU / 2g avec MXL) | ingest SRT/MXL (`INGEST_CPUS`, `INGEST_MEMORY`) |
| `--indexer-cpus N` / `--indexer-memory TAILLE` | `0.5` / `256m` | indexer (`INDEXER_CPUS`, `INDEXER_MEMORY`) |
| `--workflow-cpus N` / `--workflow-memory TAILLE` | `0.25` / `384m` | moteur de workflows (`WORKFLOW_CPUS`, `WORKFLOW_MEMORY`) |
| `--guardian-cpus N` / `--guardian-memory TAILLE` | `0.5` / `256m` | guetteur et intégrité des médias (`GUARDIAN_CPUS`, `GUARDIAN_MEMORY`) |
| `--whisper-memory TAILLE` | `3g` | grand conteneur (`FFMPEG_CONTAINER_MEMORY_LARGE`, 2 CPU) |
| `--prometheus-memory TAILLE` / `--loki-memory TAILLE` | `512m` | supervision (`PROMETHEUS_MEMORY`, `LOKI_MEMORY`) |
| `--swarm` | proposé si un cluster Swarm est détecté | installe Theia en **mode Docker Swarm avec réplicas** (nœud manager) : étiquettes de placement (nœud unique : automatiques), `deploy/swarm/mam.env`, réglages du cluster dans `deploy/swarm/local.override.env` (non versionné), images, secrets Swarm (repris du `.env` d'une installation Compose existante), déploiement, montage SMB/NFS, vérification. Sans `--swarm` : question en interactif ; avec `--yes`, reste en Compose (jamais de bascule silencieuse). Refusé si la pile Compose tourne encore (migration : docs/deployment.md, chapitre 6). Ingest MXL non pris en charge en Swarm |
| `--worker [USER@]HÔTE` | — | **Swarm avec workers** (implique `--swarm` ; répétable ou liste `A,B`, 4 au plus) : ce serveur devient le manager (PostgreSQL, Redis, MinIO, Elasticsearch, supervision, **API, indexation**), chaque HÔTE un worker FFmpeg (**chaque conteneur FFmpeg est créé sur un worker** ; 12 au plus pour tout le cluster, et par worker selon ses ressources), le **premier** porte aussi l'ingest SRT. Le script crée le cluster s'il n'existe pas (après accord), fait rejoindre chaque worker par SSH (**clé requise** : `ssh-copy-id USER@HÔTE` ; jeton d'adhésion transmis par l'entrée standard puis renouvelé), pose les étiquettes (`data`,`app` / `media` / `ingest`), règle la capacité FFmpeg (limite du cluster 12 par défaut avec plusieurs workers ; CPU par conteneur sur le plus petit worker), copie les images (`docker save \| ssh docker load`, sans registre), crée le dossier des montages sur chaque nœud, déploie, puis démarre **un service de montage SMB/NFS sur chaque nœud** (un stockage ajouté dans l'interface est monté sur tous). Adresse SRT annoncée : celle du premier worker. Pare-feu jamais modifié : **2377/tcp, 7946/tcp+udp, 4789/udp** entre les nœuds. Détails : [deployment.md](deployment.md#manager-et-workers) |
| `--compose` | — | reste en Compose même si un cluster Swarm est détecté |
| `--https NOM` | demandé (1re question) | **production** : Swarm, HTTPS par Traefik sur ce nom (ex. `theia.av`), certificat auto-signé créé et renouvelé automatiquement (autorité `secrets/tls/ca.pem` à importer dans les navigateurs) sauf `--tls-cert`/`--tls-key`. En terminal, la **première question** du script propose local ou production, puis le nom et l'accès par adresse IP. Détails : [deployment.md](deployment.md) |
| `--https-ip IP[,IP]\|auto\|off` | `auto` | production : accès aussi par adresse IP (`https://IP`, Grafana `https://IP:3000`) ; `off` : par le nom seulement |
| `--grafana-host NOM` | `grafana.<nom>` | production : nom HTTPS de Grafana |
| `--tls-cert F --tls-key F` | — | production : certificat réel (chaîne complète PEM) au lieu de l'auto-signé |
| `--no-https` | — | mode **local** : HTTP direct (port `--api-port`), sans Traefik |
| `--replicas N` | `2` | Swarm : réplicas de l'API (1 à 8), chacun avec `--api-workers` processus ; en local (port en mode host), **au plus un par nœud `mam.app`** : `scripts/swarm.sh deploy local` ramène la valeur au nombre de ces nœuds |
| `--worker-replicas N` | `1` | Swarm : réplicas de l'indexer et du transcoder (1 à 4) ; la limite des conteneurs FFmpeg reste globale |
| `--ingest-bind ADRESSE` | `127.0.0.1` | écoute SRT (`INGEST_BIND`) ; `0.0.0.0` pour recevoir du réseau |
| `--ingest-ports MIN-MAX` | `9000-9003` | plage UDP SRT (`INGEST_PORT_MIN`/`MAX`) |
| `--public-host HÔTE` | vide (détection automatique) | adresse affichée aux émetteurs SRT (`INGEST_PUBLIC_HOST`) ; avertissement si l'IP renseignée n'est pas celle de la machine |
| `--no-logs` | logs **installés** | sans Loki + Alloy (implique `--no-monitoring`) |
| `--no-monitoring` | supervision **installée** | sans Grafana, Prometheus, Alertmanager, Jaeger, exporters |
| `--no-swagger` | Swagger **activé** | sans `/docs` ni `/openapi.json` (`API_DOCS_ENABLED=false`) |
| `--ffmpeg-cpus N\|auto` | `auto` (mémorisé) | CPU par conteneur FFmpeg (`FFMPEG_CONTAINER_CPUS`), 0.5 à 16 par pas de 0,5. `auto` : CPU du serveur ÷ places (`--ffmpeg-max`), par pas de 0,5, entre 1 et 8 — toutes les places restent utilisables et chaque transcodage ou contrôle PAD va plus vite (6 vCPU, 4 places : 1,5). Une valeur plus grande réduit les places (avertissement) |
| `--no-gpu` | détection **activée** | ni détection ni configuration NVIDIA ; transcodage et contrôle PAD sur CPU (`FFMPEG_NVENC=off`, `FFMPEG_OPENCL=off`, `FFMPEG_WHISPER_GPU=off` : brique Transcription indisponible) |
| `--mxl-domain CHEMIN` | MXL **activé**, `/dev/shm/mxl` | domaine MXL de l'hôte (`MXL_DOMAIN`), ajoute `docker-compose.mxl.yml` et l'image d'ingest MXL (§ 10 bis) ; avec `--swarm` : `deploy/swarm/stack.mxl.yml` et l'image `mam-media-mxl`, domaine du nœud de l'ingest (premier `--worker` s'il y en a ; docs/deployment.md, chapitre 10) |
| `--no-mxl` | — | sans ingest MXL (image d'ingest standard) |
| `--with-logs` / `--with-monitoring` / `--with-swagger` / `--with-gpu` | — | réactivent un composant désactivé auparavant |
| `--logs-retention JOURS` | `7` | logs dans Grafana / Loki (`LOGS_RETENTION_DAYS`) |
| `--audit-retention JOURS` | `90` | journal d'audit, page Activité et Loki (`AUDIT_RETENTION_DAYS` ; 0 : sans limite) |
| `--jobs-retention JOURS` | `30` | jobs terminés : envois Send to, scans de stockage, jobs de workflow avec leurs étapes, travaux média et fichiers produits (`JOBS_RETENTION_DAYS` ; 0 : conservés) |
| `--metrics-retention DURÉE` | `15d` | métriques Prometheus (`PROMETHEUS_RETENTION`, ex. `4w`) |
| `--proxy-height LIGNES` | `576` | hauteur maximale des proxys H.264 (`PROXY_MAX_HEIGHT` : 576 SD, 720, 1080) |
| `--set CLÉ=VALEUR` | — | tout autre réglage non secret (répétable), ex. `--set PROXY_CRF=26` ; liste : `--settings` |
| `--settings` | — | affiche les réglages proposés (valeurs actuelles) et les variables acceptées par `--set`, sans rien modifier |
| `--no-build` / `--no-start` | — | sans reconstruction / configuration seule |

### Modifier un réglage sans éditer `.env`

Le script écrit lui-même les réglages : **aucune édition à la main** de `.env` (Compose) ni de
`deploy/swarm/mam.env` (Swarm) n'est nécessaire.

- **Au lancement** (terminal, sans `--yes` ni `--check`) : un avertissement demande d'abord de confirmer que la
  configuration est correcte (un `.env` existant est conservé et appliqué tel quel) ; « non » arrête le script sans
  rien modifier. Les réglages sont ensuite proposés par thème ; pour chaque groupe, le script affiche les valeurs en
  place puis demande s'il faut les modifier (Entrée : valeur inchangée ; valeur invalide : redemandée) :
  - **capacité** : processus et mémoire de l'API (`auto` = 512 Mo par processus, 1 Go au moins), conteneurs FFmpeg
    sur CPU (12 au plus), Elasticsearch, PostgreSQL, MinIO ;
  - **base de données** : dossier des sauvegardes locales (`DB_BACKUP_HOST_ROOT`, `/srv/DB_PGSQL` par défaut ; en changer ne
    déplace pas les copies déjà faites) ; en Swarm avec un worker, réplique de PostgreSQL (`POSTGRES_REPLICA`, oui par défaut),
    qui prend le relais si la base tombe en panne ([détail](deployment.md#réplique-de-postgresql)) ; question toujours posée ;
  - **traitements sur GPU** (questions toujours posées, sauf avec `--no-gpu`) : nombre de conteneurs GPU par serveur de
    traitement (`FFMPEG_MAX_GPU_CONTAINERS`, 0 à 8 ; `auto` met 4 quelle que soit la carte, à augmenter sur une grosse carte),
    puis mémoire d'une transcription Whisper (`FFMPEG_CONTAINER_MEMORY_GPU`, 1536m par défaut, sans option), à augmenter si
    une transcription échoue avec le code 137 (mémoire épuisée) ;
  - **durées de conservation et proxys** : logs, journal d'audit, jobs, métriques, hauteur des proxys ;
  - **ressources par service** : CPU et mémoire du FFmpeg, du transcoder, de l'ingest, de l'indexer, du moteur de
    workflows, de Prometheus et de Loki (« défaut » = valeur du service).

  Une valeur déjà donnée par option (`--api-workers`, `--ffmpeg-max`, `--profile`…) n'est pas redemandée.
- **Organisation du script** : `scripts/install.sh` donne l'ordre des étapes ; chaque étape est un fichier de
  `scripts/lib/install/`.
- **Ressources par service** : options dédiées (`--ffmpeg-memory`, `--ingest-cpus`, `--ingest-memory`…, tableau
  ci-dessus). En Compose, écrites dans `.env` ; en Swarm, dans les réglages du cluster
  (`deploy/swarm/local.override.env`), lus après `deploy/swarm/local.env` et donc prioritaires. En Swarm, une
  relance sans option conserve toutes les valeurs de capacité précédentes (processus et mémoire de l'API, réplicas,
  FFmpeg, Elasticsearch, PostgreSQL, MinIO, ressources par service) ; une valeur invalide dans ce fichier est
  ignorée, jamais recopiée. Exemple, manager d'un cluster à deux machines de 12 cœurs / 16 Go (limites cumulées
  sur le manager ≈ 12 Go, le reste pour Grafana, les exporters et le système) :

```bash
scripts/install.sh --swarm --worker mam@IP_DU_WORKER \
  --api-workers 4 --api-memory 2g --pg-memory 1g --es-heap 1g --minio-memory 1g \
  --ffmpeg-max 6 --ffmpeg-cpus 2 --ffmpeg-memory 768m \
  --ingest-cpus 2 --ingest-memory 1g --indexer-cpus 1 --indexer-memory 512m \
  --transcoder-cpus 1 --transcoder-memory 768m --prometheus-memory 768m --loki-memory 512m
```
- **Par option**, pour une exécution automatisée : `--logs-retention`, `--audit-retention`, `--jobs-retention`,
  `--metrics-retention`, `--proxy-height`, et `--set CLÉ=VALEUR` pour toute autre variable non secrète de
  `.env.example` (`scripts/install.sh --settings` en donne la liste et les valeurs actuelles) :

```bash
scripts/install.sh --yes --no-build --audit-retention 180 --set PROXY_CRF=26
```

`--set` refuse : un **secret** (mot de passe, clé, jeton : jamais en argument de commande, voir « Secrets ») ; une
variable qui a **sa propre option** (ex. `FFMPEG_MAX_CONTAINERS` → `--ffmpeg-max`) ; une **valeur interne**
(`POSTGRES_USER`, `S3_BUCKET`, adresses des services…) dont le changement couperait l'accès aux données ; une
variable inconnue ; une valeur contenant autre chose que lettres, chiffres et `. _ : / @ , + % -`. Les valeurs
choisies sont conservées aux exécutions suivantes ; les services concernés sont recréés par le démarrage
(`docker compose up -d`, ou `docker stack deploy` en Swarm).

Les choix de composants sont mémorisés dans `.env` (`MAM_INSTALL_LOGS`, `MAM_INSTALL_MONITORING`,
`MAM_INSTALL_SWAGGER`, `MAM_INSTALL_GPU`, `MAM_INSTALL_MXL` : chemin du domaine, `off`, ou vide pour le défaut) :
une réexécution sans option garde la configuration en place. Exception : MXL n'est pas activé, pour une
exécution seulement, s'il manque de l'espace disque pour construire son image (choix non mémorisé). Une
installation antérieure qui n'avait pas ces variables reçoit les nouveaux défauts (tout activé) : passer
`--no-…` une fois pour garder un composant retiré.

**GPU NVIDIA**, étape 2 du script (aussi en `--check`, sans modification) :

| Situation | Comportement |
|---|---|
| `--no-gpu` | rien n'est détecté ni modifié ; transcodage CPU |
| aucune carte NVIDIA | message, transcodage CPU |
| carte présente, `nvidia-smi` absent ou en erreur | avertissement, transcodage CPU ; **le pilote n'est jamais installé par le script** |
| pilote OK, toolkit déjà configuré (`nvidia-ctk` + runtime `nvidia` dans `docker info`) | rien n'est modifié |
| pilote OK, toolkit absent, distribution prise en charge | après confirmation (ou `--yes`) : installation de `nvidia-container-toolkit` (dépôt officiel NVIDIA pour Debian/Ubuntu, RHEL/Fedora, SUSE ; paquet de la distribution pour Arch), `nvidia-ctk runtime configure --runtime=docker`, **redémarrage de Docker** (les conteneurs de la machine redémarrent) |
| distribution non prise en charge, pas de sudo, ou refus / exécution non interactive sans `--yes` | configuration inchangée, transcodage CPU, marche à suivre affichée |

Après le démarrage, le script demande au lanceur FFmpeg un **encodage d'essai `h264_nvenc` dans un conteneur de
job muni du GPU** (le même contrôle que pour les jobs) et affiche le résultat : « Transcodage GPU NVIDIA (NVENC)
vérifié » ou la raison du mode CPU. Chaque job refait ce choix (`FFMPEG_NVENC=auto`). De même, une **analyse EBU R 103
d'essai en OpenCL** (contrôle PAD des envois Send to, résultat vérifié) : « Contrôle PAD EBU R 103 sur GPU NVIDIA
(OpenCL) vérifié » ou la raison du CPU (`FFMPEG_OPENCL=auto` ; réglable aussi dans Paramètres → Contrôle PAD). Enfin,
une **transcription d'essai Whisper sur GPU (CUDA)** : « Transcription Whisper sur GPU NVIDIA (CUDA) vérifiée », ou un
avertissement « transcription Whisper indisponible, GPU NVIDIA obligatoire » avec la raison (la brique Transcription
échoue sans GPU détecté ; aussi avec `--no-gpu`). Avec NVENC, le décodage NVDEC et les filtres CUDA sont utilisés pour
les sources 4:2:0, avec retour automatique au CPU.

**Swarm avec workers** (`--swarm --worker`) : les conteneurs FFmpeg tournent sur les workers, pas sur le manager. Le
contrôle ci-dessus est alors fait **sur chaque worker** par SSH (étape « GPU des workers », mêmes cas que le tableau ;
sudo du worker : sans mot de passe, ou saisi dans une session SSH interactive, terminal requis) et le manager est
ignoré ; essais NVENC, OpenCL et Whisper (CUDA) par le lanceur de chaque worker en fin d'installation. Ordre de préparation d'un
worker (SSH, pilote, pare-feu, adhésion) : [deployment.md](deployment.md), « Manager et workers ».

Étapes affichées par le script :

1. **Prérequis.**
2. **`.env`** : créé depuis `.env.example` (droits 600). Chaque valeur `change-me…` reçoit un secret aléatoire
   distinct (`openssl rand`), et `DATABASE_URL` est construite avec le mot de passe généré. Les secrets ne sont
   jamais affichés.
3. **`docker-compose.override.yml`** : l'API et Grafana sont publiés sur le réseau (`MAM_API_BIND`,
   `CONSOLES_BIND`) ; la console MinIO, Prometheus, Alertmanager, Jaeger et les exporters, sans authentification
   ou réservés à l'administration, restent sur 127.0.0.1 ; Loki n'est publié sur aucun port.
4. **Dossier des stockages**, avec contrôle de la propagation.
5. **Construction des images** : 10 à 20 min au premier passage, bmx compris ; 20 à 40 min de plus pour l'image
   d'ingest MXL (SDK MXL, Rust, vcpkg) la première fois. Le domaine MXL (`/dev/shm/mxl`) est créé vide avant.
6. **Démarrage** : les migrations sont appliquées par l'API. Les conteneurs de services retirés de la pile
   (ex. Kibana, Filebeat) sont supprimés (`--remove-orphans`), leurs volumes conservés. Avec les logs, le script
   vérifie que Loki est sain et que Grafana reçoit les logs de l'API.
7. **Vérification** : `/health`, `/ready`, services en marche, `/docs`, essais GPU (NVENC, OpenCL, Whisper), page de première
   configuration. Un récapitulatif liste les accès : interface, Swagger, Grafana et ses logs (avec la commande
   `ssh -L` pour les consoles locales) et le mode de transcodage.

**Réexécution sans risque** :

- un `.env` existant n'est jamais réécrit : seules les variables apparues depuis dans `.env.example` sont
  ajoutées ;
- un override sans la marque `# Généré par scripts/install.sh` n'est jamais remplacé ;
- les volumes et les données sont conservés ;
- le script refuse de créer un `.env` neuf si le volume `mam_pgdata` existe déjà, car le mot de passe de la base
  serait perdu.

**Le script ne fait pas** : installer Docker, ouvrir le pare-feu, déclarer des stockages, créer des comptes ni
planifier les sauvegardes. Voir [§ 17](#17-récapitulatif-des-points-à-configurer-à-la-main).

Tests du script : `tests/test_install_script.py`. Ils couvrent les prérequis, les secrets, l'idempotence, les
refus et les ports publiés (validés par `docker compose config`). Ils s'exécutent avec un faux démon Docker :
une installation complète sur un serveur vierge reste à vérifier sur une machine de test.

### 3.2 Installation manuelle (équivalent)

```bash
cp .env.example .env && chmod 600 .env
# remplacer CHAQUE valeur change-me… par un secret : openssl rand -hex 24
# DATABASE_URL=postgresql+psycopg://mam:<POSTGRES_PASSWORD>@postgres:5432/mam
# ajouter : COMPOSE_PROJECT_NAME=mam, DOCKER_GID=$(stat -c %g /var/run/docker.sock), STORAGE_HOST_ROOT=/srv/mam/storages
sudo mkdir -p /srv/mam/storages
docker compose build && docker compose up -d
```

Sans override, `docker-compose.yml` publie l'API sur `0.0.0.0:8000` et la console MinIO sur `0.0.0.0:9001`.
Restreindre la console MinIO dans un override, comme le fait le script.

## 4. Configuration

### 4.1 Fichiers

| Fichier | Versionné | Contenu |
|---|---|---|
| `.env` | **non** (secrets, 600) | toutes les variables, lues par Compose et par les services (`env_file`) |
| `.env.example` | oui | référence commentée de chaque variable, valeurs de développement |
| `docker-compose.yml` | oui | pile de base |
| `docker-compose.logs.yml` / `docker-compose.monitoring.yml` | oui | logs (Loki, Alloy) / supervision (Grafana), installés par défaut |
| `docker-compose.mxl.yml` | oui | ingest MXL (image `media-mxl`, domaine monté sur `/mxl`), installé par défaut |
| `docker-compose.override.yml` | **non** | spécifique au serveur : ports publiés |
| `secrets/grafana_admin_password` | **non** (dossier 700) | mot de passe administrateur Grafana (saisi à l'installation), lu par Grafana via `GF_SECURITY_ADMIN_PASSWORD__FILE` |
| `COMPOSE_FILE` (dans `.env`) | — | liste des fichiers chargés par chaque `docker compose …`, séparés par `:` |

Pour changer un réglage, passer par le script plutôt qu'éditer `.env` : `scripts/install.sh --set CLÉ=VALEUR` (ou les
questions au lancement, voir « Modifier un réglage sans éditer `.env` ») ; il recrée lui-même les services. Si `.env` a
malgré tout été modifié à la main (secrets, par exemple), recréer les services concernés : `docker compose up -d
<service>`. Un simple `restart` ne relit pas `.env`.

### 4.2 Ports

| Port | Service | Exposition par défaut (script) |
|---|---|---|
| 8000/tcp (`MAM_API_PORT`) | interface web + API (`/docs` si `API_DOCS_ENABLED=true`) | réseau (`MAM_API_BIND`), **sans TLS** |
| 9001/tcp | console MinIO | 127.0.0.1 |
| 9000-9003/udp | ingest SRT | 127.0.0.1 (`INGEST_BIND`) |
| 3000/tcp | Grafana (authentifié) | réseau (`CONSOLES_BIND`, défaut 0.0.0.0), **sans TLS** |
| 9090/tcp | Prometheus (facultatif) | 127.0.0.1 |

Aucun port de données (PostgreSQL, Redis, S3, Elasticsearch, Loki) n'est publié. Grafana suit `CONSOLES_BIND` ;
pour une autre exposition, modifier l'override et retirer sa ligne de marque pour que le script ne le régénère
plus, et **ne jamais rediriger ces ports vers Internet**.
L'exposition sur Internet demande TLS : voir le routage Traefik de [deployment.md](deployment.md).
Ports internes (8090 lanceur FFmpeg, 8091 montage des stockages, 9100 métriques, 5432, 6379, 9000, 9200, 3100,
4318…) et liaisons entre services : [services.md, « Liaisons entre services »](services.md#liaisons-entre-services).

### 4.3 Chemins

| Chemin | Où | Rôle |
|---|---|---|
| `STORAGE_HOST_ROOT` (`/srv/mam/storages`) | hôte | un sous-dossier par stockage monté (`<id>`) ; vu en `/storages` par les services |
| volume `mam-ffmpeg-work` → `/work` | transcoder, conteneurs FFmpeg | dossiers temporaires des jobs (supprimés à la fin) |
| volume `mam_ingestwork` → `/ingest` | ingest | enregistrements SRT et MXL en cours |
| `MXL_DOMAIN` (`/dev/shm/mxl`) → `/mxl` | hôte ; api, ingest (lecture seule) | domaine MXL où les applications de production écrivent leurs flux (tmpfs ; recréé vide par Docker au démarrage s'il a disparu) |
| `DB_BACKUP_HOST_ROOT` (`/srv/DB_PGSQL`) → `/DB_PGSQL` | transcoder (Compose), db-backup (Swarm) | sauvegardes locales de la base (dossier `BACKUP`), actives par défaut |
| `~/mam-backups` (`BACKUP_DIR`) | hôte | sauvegardes (`scripts/backup.sh`) |
| `/var/run/docker.sock` | ffmpeg-launcher ; Alloy (lecture seule) | création des conteneurs FFmpeg ; lecture des logs |

### 4.4 Variables d'environnement principales

La liste complète, commentée, est dans `.env.example`.

**Secrets** (générés par le script, à conserver en lieu sûr) :

| Variable | Usage |
|---|---|
| `POSTGRES_PASSWORD` (et dans `DATABASE_URL`) | base PostgreSQL |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` | compte racine MinIO, utilisé par les services |
| `ES_PASSWORD` | compte `elastic` |
| `LAUNCHER_TOKEN` | transcoder ↔ ffmpeg-launcher (obligatoire) |
| `MOUNTER_TOKEN` | api ↔ storage-mounter (obligatoire) |
| `MAM_SECRET_KEY` | chiffrement des secrets saisis dans l'interface (mot de passe du compte de service AD/LDAP) ; jamais en base ; la perdre impose de ressaisir ces secrets |
| `LOGS_RETENTION_DAYS`, `AUDIT_RETENTION_DAYS`, `LOKI_MEMORY`, `ALLOY_MEMORY` | logs (sauf `--no-logs`) : rétention (7 j ; journal d'audit 90 j, aussi en base), mémoire ; aucun secret |
| `GRAFANA_ADMIN_USER` (le mot de passe est dans `secrets/grafana_admin_password`, pas dans `.env`), `ES_MONITOR_PASSWORD`, `PG_MONITOR_PASSWORD` | supervision |

**Réglages courants** (à changer par `scripts/install.sh --set CLÉ=VALEUR` ou l'option indiquée ; valeurs actuelles :
`scripts/install.sh --settings`) :

| Variable | Défaut | Rôle |
|---|---|---|
| `MAM_ENV`, `LOG_LEVEL`, `LOG_FORMAT` | production, INFO, json | logs JSON sur stdout |
| `API_DOCS_ENABLED` | `true` (script ; `--no-swagger` → `false`) | Swagger UI `/docs`, `/openapi.json` ; documentation seule, chaque appel reste authentifié |
| `MAX_UPLOAD_BYTES` | 500 Mo | taille maximale d'un import par l'interface |
| `SESSION_TTL_SECONDS`, `SESSION_IDLE_SECONDS` | 12 h, 1 h | sessions |
| `PASSWORD_MIN_LENGTH` | 12 | mots de passe |
| `FFMPEG_MAX_CONTAINERS` | 4 | conteneurs FFmpeg simultanés (**12 au maximum**, une valeur supérieure est ramenée à 12) |
| `FFMPEG_MAX_GPU_CONTAINERS` | 0 (4 par le script avec un GPU) | conteneurs NVENC en plus des places CPU, bornés à 8 (sessions NVENC), à 12 conteneurs au total et à la mémoire du serveur ; 0 : les jobs NVENC prennent des places CPU, comme avant |
| `FFMPEG_LIVE_MAX` | 0 | places au plus pour les proxys en direct des ingests (0 : limite − 1 ; jamais toutes les places, il en reste toujours une pour les vignettes et proxys) |
| `API_WORKERS` | 2 | processus de l'API (uvicorn) ; métriques Prometheus agrégées entre processus. 3 sur un serveur à 6 vCPU très sollicité |
| `API_CPUS` | 2 | Swarm : limite CPU de chaque réplica de l'API (`deploy/swarm/<env>.env`) |
| `API_MEMORY` / `POSTGRES_MEMORY` / `MINIO_MEMORY` / `REDIS_MEMORY` | 1g / 512m / 1g / 384m | limites mémoire vive, sans rapport avec la place sur le disque (test de charge : 401, 70, 701 et 4 Mio au plus) ; `API_MEMORY` à augmenter avec `API_WORKERS` (~400 Mio par processus) |
| `FFMPEG_CONTAINER_CPUS` / `_MEMORY` | calculé (`--ffmpeg-cpus`) / 768m | ressources par conteneur de job |
| `FFMPEG_CONTAINER_CPUS_BURST` | 2 | CPU qu'un job peut prendre quand le serveur en a de libres (sans effet sur le nombre de places) ; égal à `FFMPEG_CONTAINER_CPUS` : limite fixe |
| `FFMPEG_NVENC` | auto | NVENC si un GPU NVIDIA est réellement utilisable, sinon libx264 |
| `FFMPEG_OPENCL` | auto | contrôle PAD : analyse EBU R 103 sur GPU NVIDIA (OpenCL) si réellement utilisable, sinon CPU |
| `PROXY_MAX_HEIGHT`, `PROXY_CRF`, `PROXY_PRESET` | 576 (SD), 28, ultrafast | proxys (toujours H.264 / MP4) en **définition standard** : 576 lignes au plus, largeur selon les proportions en pixels carrés (1024×576 pour du 16:9), jamais agrandis ; le proxy en direct suit la même hauteur. Installations antérieures : `.env` garde sa valeur (720) jusqu’à modification (de même `PROXY_PRESET=veryfast`) |
| `PIVOT_MAX_BYTES`, `PIVOT_MIN_FREE_BYTES` | 20 Gio, 5 Gio | format pivot |
| `SEND_CONCURRENCY`, `PAD_QC_FPS` | 2, 1 | envois Send to ; `PAD_QC_FPS` : valeur par défaut de Paramètres → Contrôle PAD |
| `STORAGE_STABLE_SECONDS` | 60 | délai de stabilité avant d'indexer un fichier (copie terminée) |
| `STORAGE_MEDIA_EXTENSIONS`, `STORAGE_SCAN_MAX_FILES`, `STORAGE_SCAN_WORKERS`, `STORAGE_MAX_STORAGES` | voir `.env.example` | indexation des stockages |
| `INGEST_*` | voir § 10 | ingest SRT et MXL (`INGEST_CPUS` / `_MEMORY` : 4 / 2g avec MXL, pour l'encodage temps réel) |
| `MXL_DOMAIN` | `/dev/shm/mxl` (script) | domaine MXL de l'hôte ; vide = MXL désactivé |
| `MXL_X264_PRESET`, `MXL_X264_QUANTIZER`, `MXL_STALL_SECONDS` | veryfast, 20, 15 | encodage à la réception d'un flux MXL ; fin d'enregistrement quand le flux ne produit plus rien |
| `LDAP_TIMEOUT_SECONDS`, `LDAP_POLL_SECONDS` | 10, 30 | délai réseau LDAP ; vérification par l'indexer des synchronisations à lancer (le reste de la configuration AD/LDAP se fait dans l'interface) |
| `SEARCH_BACKEND` | elasticsearch | `postgres` = recherche SQL seule |
| `ES_JAVA_OPTS`, `ES_MEMORY` | 512 Mo, 2 Go | mémoire Elasticsearch (limite : max(2 × tas, tas + 1,5 Go) ; ~1,1 Go résidents mesurés avec un tas de 512 Mo) |
| `INDEXER_*`, `TRANSCODER_*`, `SEARCH_SYNC_*` (CPUS / MEMORY) | voir `.env.example` | limites des conteneurs |

Le détail de chaque variable se trouve dans le [« Variables d'environnement »](configuration.md#variables-denvironnement).

## 5. Premier démarrage

1. Ouvrir `http://IP_DU_SERVEUR:8000/`. Tant qu'aucun administrateur n'existe, l'interface redirige vers la
   **page de configuration** (`#/setup`). Y saisir le **code d'installation** (affiché à la fin de `scripts/install.sh`,
   ou `docker compose exec api python -m mam.cli setup-code` ; Swarm : `scripts/swarm.sh setup-code`) et créer le compte administrateur initial : un **identifiant** (2 à 64
   caractères : lettres sans accent, chiffres, `. _ - @` ; pas besoin d'adresse e-mail), une adresse e-mail
   facultative, un mot de passe de 12 caractères minimum. On se connecte ensuite avec l'identifiant (ou l'e-mail).
   La page se ferme dès qu'un administrateur existe. **Aucun compte par défaut** n'est créé, et aucun mot de passe
   connu n'existe.
   - Hors navigateur : `docker compose exec api python -m mam.cli create-user <identifiant> --admin [--email <e-mail>]`. Le mot de passe
     est demandé de façon interactive.
2. **Utilisateurs, groupes** (Administration) : créer les comptes nominatifs.
   Avec Active Directory / LDAP, les comptes peuvent aussi être synchronisés depuis l'annuaire (§ 5.1).
3. **Dossiers** : créer l'arborescence et définir les droits (Interdit / Lecture seule / Modification, hérités par
   les sous-dossiers).
4. **Paramètres** : choisir le format pivot (défaut MXF XDCAM HD422, voir § 9).
5. **Stockage** : déclarer les partages SMB/NFS (§ 7).

### 5.1 Annuaire AD/LDAP (facultatif)

Les comptes peuvent être créés et mis à jour depuis Active Directory ou un annuaire LDAP ; ils se connectent alors
avec leur mot de passe de l'annuaire. Tout se configure dans **Administration → Annuaire AD/LDAP** : aucun fichier à
modifier. Détails fonctionnels : [« Annuaire AD/LDAP »](access-control.md#annuaire-adldap-synchronisation-des-comptes).

Prérequis :

- `MAM_SECRET_KEY` dans `.env` (générée par le script ; ajoutée aussi aux installations existantes à la
  réexécution) : elle chiffre le mot de passe du compte de service en base. Sans elle, l'écran le signale et
  refuse d'enregistrer le mot de passe ;
- flux réseau sortant du serveur Theia vers un contrôleur de domaine : **636/tcp (LDAPS)** ou **389/tcp
  (StartTLS)** ; aucune connexion LDAP en clair n'est possible ;
- le **nom DNS du contrôleur tel qu'il figure dans son certificat** (le certificat et le nom sont toujours
  vérifiés), et le certificat PEM de l'autorité interne (AD CS) si le système ne la reconnaît pas ;
- un **compte de service en lecture seule** (lecture des comptes et de `memberOf` sous la base DN) ;
- au moins un **administrateur local** dans Theia : il reste utilisable si l'annuaire est injoignable.

Mise en service :

1. Remplir les sections dans l'ordre : **1** nom du serveur et chiffrement (port vide = 636 ou 389), **2** compte
   de service et mot de passe, **3** type d'annuaire « Active Directory » et base DN (« Proposer à partir du nom du
   serveur »), **4** correspondances *groupe de l'annuaire → groupe Theia*, facultatives (créer d'abord les groupes
   Theia et leurs droits). Les étapes faites s'affichent en tête du formulaire.
2. **Tester la connexion** : chaque étape (connexion, chiffrement et certificat, compte de service, recherche,
   attributs) est vérifiée, avec un aperçu de 5 comptes.
3. Cocher l'activation, **Enregistrer** : la première synchronisation démarre dans la minute (worker indexer),
   puis selon la fréquence (**une fois par jour par défaut**) ; « Synchroniser maintenant » à tout moment.
4. Suivre le résultat sur le même écran (comptes créés, mis à jour, absents, erreurs) et dans Utilisateurs (badge
   « Annuaire »).

Comptes absents de l'annuaire : **signalés** par défaut, ou désactivés (règle configurable, seuil de protection) ;
jamais supprimés. Les comptes locaux ne sont jamais modifiés.

## 6. Lancement, arrêt et commandes utiles

Toutes les commandes se lancent depuis le dossier d'installation. `COMPOSE_FILE`, dans `.env`, inclut les
fichiers facultatifs.

```bash
docker compose up -d                       # démarrer / appliquer une modification de configuration
docker compose stop                        # arrêter (données conservées)
docker compose ps                          # état et santé
docker compose logs -f api transcoder      # logs (JSON) d'un ou plusieurs services
curl -s http://127.0.0.1:8000/health       # vivant
curl -s http://127.0.0.1:8000/ready        # dépendances prêtes (base, Redis, stockage objet)
docker ps --filter label=mam.ffmpeg-job    # conteneurs FFmpeg de jobs en cours (12 au plus)

docker compose exec api python -m mam.cli reconcile             # remettre en file les éléments bloqués
docker compose exec api python -m mam.cli reindex               # reconstruire l'index de recherche
docker compose exec api python -m mam.cli reindex --repair      # réparer l'index en place
docker compose exec api python -m mam.cli reprobe --dry-run     # médias indexés sans type détecté
docker compose exec api python -m mam.cli openapi -o /tmp/openapi.json
docker compose exec api alembic current                         # version du schéma
```

`docker compose down` retire les conteneurs mais garde les volumes. **`docker compose down -v` supprime toutes
les données** : base, médias MinIO, index. C'est irréversible.

## 7. Stockages SMB / NFS et stockages `ply`

Les stockages se déclarent **dans l'interface**, menu **Stockage** (droit `storages.manage`). Aucun fichier de
configuration n'est à écrire, et les identifiants SMB ne doivent jamais être placés dans un fichier.

Fonctionnement :

- `storage-mounter` lit la configuration en base toutes les 10 s et monte chaque partage sous
  `STORAGE_HOST_ROOT/<id>`, avec les options `nosuid,nodev,noexec,soft`, **en lecture seule par défaut**.
- Les autres services voient les montages par propagation.
- Le mot de passe SMB va de l'API au service de montage, qui le stocke dans son volume privé (fichier 0600). Il
  n'est ni en base, ni dans les logs, ni réaffiché.

| Champ du formulaire | SMB | NFS |
|---|---|---|
| Serveur / partage | `//nas1.local/videos` | `nas1.local:/export/videos` |
| Authentification | compte + mot de passe (+ domaine) | aucune : l'export autorise l'**adresse IP du serveur Theia** (`sec=sys`) |
| Droits sur les fichiers | ceux du compte SMB | lisibles (et inscriptibles si écriture) par l'**UID 10001** ou par tous |
| Accès | lecture seule (défaut) ou écriture | idem |
| Utilisation | **Indexé** (médiathèque) ou **Playout (`ply`)** | idem |

Exemple d'export NFS côté serveur de fichiers (`/etc/exports`), en remplaçant l'IP par celle du serveur Theia :

```
/export/videos  192.0.2.30(ro,sync,no_subtree_check,all_squash,anonuid=10001,anongid=10001)
```

- **Tester avant d'enregistrer** : le bouton « Tester » monte le partage dans un dossier temporaire, vérifie la
  lecture (et l'écriture si demandé), puis démonte. Le message d'erreur est explicite : identifiants refusés,
  serveur injoignable, partage introuvable…
- **Droits constatés** : affichés sur la carte du stockage (`rw`, `ro`, `wo`, `none`). Ce sont ceux de l'UID
  10001, mesurés à chaque montage puis toutes les heures.
- **Stockage `ply` (playout)** : destination des envois Send to (§ 11). Il n'est **jamais indexé ni surveillé**,
  doit être monté **en écriture**, et ne peut pas recevoir d'ingest.
- **Suppression** : possible seulement une fois le stockage **déconnecté**, en tapant le mot `Supprimer`. Les
  médias indexés depuis ce stockage sont retirés de Theia, mais **aucun fichier n'est supprimé sur le partage**.
- Serveurs de **test** SMB/NFS, jamais en production : `docker-compose.storage-test.yml`. Voir [ingest.md](ingest.md#stockages-smbnfs).

Détails : [« Stockages SMB/NFS »](ingest.md#stockages-smbnfs).

## 8. Indexation, recherche et watch folders

- **Import direct** : bouton « Déposer » de l'interface ou `POST /assets` (jusqu'à `MAX_UPLOAD_BYTES`). Le
  fichier va dans MinIO, puis le job d'indexation (ffprobe : type, durée, dimensions…) et les dérivés suivent.
- **Indexation en place d'un stockage** : « Indexer maintenant » ou intervalle périodique.
  - L'original reste sur le partage ; seuls la vignette, le proxy et le pivot vont dans MinIO.
  - La clé unique (stockage + chemin) empêche tout doublon.
  - Un fichier disparu est marqué « absent du stockage », jamais supprimé.
  - Un stockage non monté n'est jamais scanné : une coupure ne passe pas pour une suppression.
- **Watch folder** : la **surveillance d'un stockage SMB/NFS** (« Activer la surveillance » sur sa carte).
  - Un scan initial est lancé, puis des scans périodiques (`watch_interval_seconds`, 60 s minimum, défaut
    120 s), car inotify ne voit pas les écritures des autres clients d'un partage réseau.
  - Un fichier n'est indexé qu'après deux observations identiques (taille et date) espacées de
    `STORAGE_STABLE_SECONDS` : un fichier en cours de copie n'est jamais ingéré.
  - Après une reconnexion, un scan de réconciliation est lancé.
  - Theia **ne déplace, ne renomme ni ne marque jamais** les fichiers source : le suivi est en base.
- **Point à configurer à la main** : il n'existe **pas de watch folder sur un simple dossier local** de l'hôte.
  Pour en obtenir un, partager ce dossier en SMB ou NFS et le déclarer comme stockage. En production, aucun disque
  local partagé n'est supposé.
- **ID des assets** : chaque média reçoit à sa création un ID de 6 caractères (A-Z, 0-9, ex. `K8M3QZ`), unique,
  affiché « ID » dans la fiche, la bibliothèque et la page Jobs ; le taper dans la recherche (casse indifférente)
  retrouve le média, comme un morceau de l'ID d'au moins 3 caractères (`K8M`, `M3QZ`). Après une mise à jour qui l'introduit (migration 0029), lancer `python -m mam.cli reindex`.
- **Recherche** : par l'API uniquement (Elasticsearch, analyse française, préfixe, accents et casse ignorés),
  avec repli automatique en SQL si Elasticsearch est indisponible. Pour reconstruire l'index :
  `python -m mam.cli reindex` (§ 6). Une réparation nocturne `--repair` est conseillée (§ 14).

Détails : [« Surveillance (watch folder) »](ingest.md#surveillance-watch-folder) et
[« Recherche »](api.md#recherche--synchronisation-vers-elasticsearch).

## 9. Jobs et transcodage

| Job | Déclenchement | Sortie |
|---|---|---|
| Indexation | après import / scan | métadonnées techniques (ffprobe) |
| Vignette | après indexation | JPEG (`THUMBNAIL_WIDTH`) |
| Proxy vidéo | après indexation | **toujours H.264 dans un MP4**, en **SD** (≤ `PROXY_MAX_HEIGHT`, 576 lignes), lisible dans le navigateur ; NVENC si disponible |
| Format pivot | automatique (option) ou « Générer le pivot » | profil de **Paramètres** : `none` (défaut), `mxf_xdcam_hd422` (recommandé), `mxf_dnxhr_hq`, `mov_prores_422` |
| Send to | fiche du média | voir § 11 |

- **Limite globale : 12 conteneurs FFmpeg actifs au maximum**, tous workers confondus (places dans Redis).
  - `FFMPEG_MAX_CONTAINERS` la réduit.
  - Le lanceur la plafonne aussi selon le CPU et la mémoire du serveur. La valeur retenue est journalisée au
    démarrage (`launcher_ready`).
  - Les jobs excédentaires attendent dans la file.
- **Conteneurs** : chaque conteneur est supprimé à la fin du job, qu'il réussisse ou échoue. Le statut, la
  progression et l'erreur restent visibles dans la page **Jobs**.
- **Relance** : depuis la page Jobs (clic droit, bouton ou clavier), ou depuis la fiche du média (« Relancer la
  création du proxy / de la vignette »). Une relance ne crée jamais de doublon.
- **Supprimer un job** : menu contextuel de la page Jobs (droit « supprimer » sur le dossier). Le job disparaît
  de la liste mais le fichier produit est conservé ; un job en attente est annulé ; un job en cours ne peut pas
  être supprimé. Migration `0028` (colonne `derivatives.removed_at`) appliquée par `scripts/install.sh`.
- **Format pivot** : il n'y a pas de transcodage si l'original est déjà conforme au profil. Le format pivot est
  distinct du format des proxys.
- **GPU NVIDIA** : le script d'installation configure `nvidia-container-toolkit` si le pilote fonctionne (voir
  §3). La détection est faite à chaque job ; le mode utilisé est affiché dans le job.
- **Poste puissant** (ex. HP Z800, 12 cœurs, 16 Go, Quadro P4000) : `scripts/install.sh --profile station`
  (API 4 processus, 5 conteneurs FFmpeg, Elasticsearch 1g, PostgreSQL 1g, MinIO 1g ; limites cumulées ≈ 12,6 Go),
  à ajuster par option (ex. `--profile station --ffmpeg-max 6` si la mémoire le permet). Le script compare la somme des limites à la mémoire de la machine et
  prévient en cas de dépassement. Valider ensuite avec le test de charge (`scripts/loadtest/`, option `--workers` pour des utilisateurs qui écrivent : [résultats](../scripts/loadtest/RESULTS-ecritures.md) ; option `--workflows N` pour N jobs de workflow simultanés qui utilisent presque toutes les briques — 30 dont Whisper, `--wf-whisper off` pour l'écarter —, résultats dans `workflows.csv` et `summary.json`).
- **Plus de débit** : augmenter `FFMPEG_MAX_CONTAINERS` (≤ 12) et `FFMPEG_CONTAINER_CPUS`, dans la limite du
  serveur. `docker compose up -d --scale transcoder=N` ne dépasse jamais la limite globale.

Détails : [« Jobs FFmpeg en conteneurs dédiés »](media-processing.md#jobs-ffmpeg-en-conteneurs-dédiés) et
[« Format pivot »](media-processing.md#format-pivot).

## 10. Ingest SRT

Le menu **Ingest** déclare des sources SRT (mode listener, chiffrement obligatoire). Chaque source utilise un
port de la plage `INGEST_PORT_MIN`–`INGEST_PORT_MAX` et un dossier cible. Le flux est enregistré sans réencodage,
avec un proxy lisible pendant la réception, puis le média est versé dans la médiathèque.

L'ingest peut écrire sur un stockage SMB/NFS non `ply`, en droits `rw` constatés.

**Configuration manuelle** pour recevoir du réseau :

- `--ingest-bind 0.0.0.0` (ou `INGEST_BIND=0.0.0.0` puis `docker compose up -d ingest`) ;
- **ouvrir la plage UDP au pare-feu**, depuis les émetteurs seulement ;
- adresse affichée aux émetteurs (`srt://HÔTE:PORT`) : par défaut détectée à chaque affichage —
  `INGEST_PUBLIC_HOST` si renseigné, sinon l'IP de `INGEST_BIND` si elle est précise, sinon l'adresse
  par laquelle vous ouvrez l'interface. Renseignez `INGEST_PUBLIC_HOST` (IP ou nom, sans port) si le
  serveur a plusieurs interfaces, est derrière un NAT, ou si vous ouvrez l'interface par `localhost`.
  Ne copiez pas un `.env` d'une machine à l'autre sans vérifier cette valeur.

Limites par enregistrement :

- durée `INGEST_MAX_DURATION_SECONDS` : 12 h ;
- taille `INGEST_MAX_BYTES` : 0, soit aucune limite ;
- arrêt propre sous `INGEST_MIN_FREE_BYTES` d'espace libre.

Détails : [« Ingest de flux SRT »](ingest.md#ingest-de-flux-srt).

### 10 bis. Ingest MXL (activé par défaut, bêta)

MXL (Media eXchange Layer) partage des flux non compressés **en mémoire, sur le même serveur** : une application
de production (encodeur, mélangeur, carte d'acquisition) écrit dans un « domaine » MXL ; Theia le lit et enregistre
les flux choisis comme médias. Fonction **bêta** : elle ne remplace ni l'ingest SRT ni les dépôts. Détails, sources
vérifiées et limites : [ingest.md, « Ingest MXL »](ingest.md#ingest-mxl-media-exchange-layer--bêta).

Prérequis :

- une application MXL sur **ce** serveur, qui écrit dans la racine des domaines (`/dev/shm/mxl`) ou dans un
  domaine en dessous (sous-dossier avec un `domain_def.json`) ;
- fichiers du domaine lisibles par l'utilisateur **10001** (droits du dossier, groupe ou `umask` de l'écrivain) ;
- 20 à 40 min et ~6 Go de disque pour la première construction (SDK MXL, Rust, vcpkg), ~1,4 Go pour l'image ;
- plusieurs cœurs pour l'encodage H.264 temps réel (`INGEST_CPUS`, 4 par défaut avec MXL ; Full HD 50p : 4 à 8).

```bash
scripts/install.sh                                # MXL activé par défaut, racine /dev/shm/mxl
scripts/install.sh --mxl-domain /srv/mxl-racine   # autre racine (mémorisée)
scripts/install.sh --no-mxl                       # retirer MXL (mémorisé)
```

Sans application MXL sur le serveur, l'activation est sans effet visible (aucun flux proposé) mais coûte la
construction de l'image (temps, disque). Si l'espace disque est insuffisant (`MXL_MIN_FREE_GB`, 10 Go par défaut)
et que l'image n'existe pas encore, le script n'active pas MXL pour cette exécution et le signale ; il l'activera à
une exécution ultérieure, une fois l'espace libéré.

**La racine n'est pas créée par le script** : Docker la crée au démarrage des conteneurs, au nom de root, et la
recrée après un redémarrage (tmpfs vidé). Un dossier sous `/dev/shm` appartenant à un utilisateur ordinaire
(uid ≥ 1000) est **effacé par systemd** à la fin de sa dernière session (`RemoveIPC=yes`, réglage par défaut) :
les conteneurs garderaient alors un dossier fantôme, invisible des applications MXL. Le script l'avertit ; la page
MXL et l'ingest l'affichent (« supprimé sur l'hôte »). Correction : `sudo chown root: /dev/shm/mxl` (ou supprimer
le dossier), puis `docker compose up -d --no-deps --force-recreate api ingest`.

**Domaine par défaut** : page **MXL (bêta)** (droit `mxl.manage`). Elle montre les domaines et leurs flux (mesures en
direct pour tous les domaines) ; chaque enregistrement lit le domaine de son flux, plusieurs domaines à la fois. Le
domaine par défaut (affiché à l'ouverture) se change avec « Changer de domaine… », **sans redémarrage** (quelques secondes), « Revenir à … » rétablit le précédent. Changer de
**racine** reste une opération d'installation (`--mxl-domain`, puis recréation de api et ingest).

Ensuite, tout se fait sur la page **MXL** (la page Ingest ne concerne que SRT) : choisir un flux (état, débit
mesuré, « Regarder en direct » : vraie vidéo H.264 288 lignes à 12,5 i/s sans son, à la demande), puis « Démarrer l'enregistrement » (flux audio, dossier, durée maximale, destination : stockage objet par défaut ou stockage SMB/NFS en lecture et écriture, comme l'ingest SRT) et
« Arrêter » : le média est créé une fois le fichier finalisé et vérifié ; vidéo en direct pendant l'enregistrement
(proxy en direct). Sans SDK dans l'image d'ingest : débit, aperçu et enregistrement indisponibles, avec la raison ;
rien n'est simulé. Droits : administrateurs (contrôlés par l'API).

Vérifier l'image : `docker compose exec ingest gst-inspect-1.0 --exists mxlsrc && echo ok` ; lister les flux du
domaine : `docker compose exec ingest mxl-info -d /mxl -l`.

**Flux MXL de test en une commande** (sans image supplémentaire) :

```bash
scripts/mxl-test-source.sh start --domain test     # vidéo 1080p25 + audio, 1 h ; options : --size --fps --pattern --duration --name
scripts/mxl-test-source.sh status                  # identifiants des flux
scripts/mxl-test-source.sh stop
```

Page MXL → sélecteur « Domaine » → `test` : les flux sont visibles, mesurés, regardables en direct et enregistrables
depuis ce domaine, sans changer le domaine par défaut. Choisir le flux vidéo, puis « Démarrer l'enregistrement ». Après `--duration` (1 h par défaut), les flux passent « arrêtés ». Le générateur écrit dans le domaine réel du serveur : à réserver aux essais.

**Démonstration en environnement de test** (jamais en production : application sans authentification, en root,
qui écrit dans la racine) : le générateur de test CBCRC, source vérifiée avec Theia.

```bash
docker compose -f docker-compose.yml -f docker-compose.mxl.yml -f docker-compose.mxl-demo.yml up -d mxl-demo-generator
ssh -L 9600:127.0.0.1:9600 SERVEUR      # puis http://localhost:9600 : domaine, résolution, « Start »
# Theia : page MXL (flux actifs, débit, « Regarder en direct »), « Démarrer l'enregistrement » puis « Arrêter » → média
docker compose -f docker-compose.yml -f docker-compose.mxl.yml -f docker-compose.mxl-demo.yml rm -sf mxl-demo-generator
```

Port : `MXL_DEMO_PORT` (9600/tcp, sur `MXL_DEMO_BIND`, 127.0.0.1 par défaut), distinct des ports SRT
(`INGEST_PORT_MIN`–`MAX`, UDP). La gateway HLS de CBCRC n'est pas proposée : ses flux ne sont pas lisibles par le
lecteur MXL standard ([ingest.md](ingest.md#ingest-mxl-media-exchange-layer--bêta)).

## 11. Envoi vers une destination (Send to)

Depuis la fiche d'un média, **Send to** livre le fichier sur un stockage **`ply`**, au profil **PAD HD**
(CST-RT-040-TV v1.2 : MXF OP1a AS-10, XDCAM HD422 1080i25, 8 pistes PCM, contrôles EBU R 103 et EBU R 128).

1. L'original est copié dans un dossier caché `.theia-send-<id>` du stockage de destination.
2. Il est analysé ; s'il est déjà conforme, il est livré tel quel.
3. Sinon, il est transcodé dans ce dossier (conteneur FFmpeg dédié et bmx), puis le fichier final subit un
   contrôle complet.
4. Le fichier est renommé de façon atomique **seulement s'il est conforme**. L'envoi passe à « Terminé » après
   relecture du fichier à destination.

Les envois sont suivis dans la page **Jobs**, section « Envois vers le playout (Send to) » :

- étape et avancement ;
- conformité, avec un **rapport téléchargeable** ;
- erreurs ;
- **Relancer** ;
- sur un envoi refusé, **Envoyer quand même (format pivot)** : un nouvel envoi livre le média au format pivot des
  Paramètres, et le produit pendant l'envoi s'il n'existe pas.

Prérequis manuels :

- un stockage SMB/NFS déclaré avec l'utilisation **Playout (`ply`)**, monté en écriture ;
- le droit de dépôt sur le dossier rattaché à ce stockage.

Un nom déjà présent n'est jamais écrasé sans confirmation.

Détails : [« Send to »](ingest.md#send-to-envoi-vers-le-playout).

## 12. Logs et supervision (installés par défaut)

Tous les services écrivent des logs JSON sur stdout (`docker compose logs`). Les mots de passe, jetons et
contenus de fichiers n'y figurent jamais.

| Composant | Activation | Accès |
|---|---|---|
| Loki + Alloy | par défaut (`--no-logs` pour s'en passer) ; rien à préparer (aucun compte ni secret) | dans Grafana : tableau de bord « Theia — Logs » (`/d/mam-logs`), Explore (source « Logs Theia (Loki) ») ; rétention `LOGS_RETENTION_DAYS` (7 j) |
| Grafana, Prometheus, Alertmanager, Jaeger, exporters | par défaut (`--no-monitoring`), ou `docker compose --profile setup run --rm observability-setup` puis `up -d` | `http://IP:3000`, compte choisi à l'installation (`GRAFANA_ADMIN_USER`), mot de passe dans `secrets/grafana_admin_password` |

Grafana est joignable sur `http://IP_DU_SERVEUR:3000` (connexion obligatoire ; inscription et accès anonyme
désactivés, protection contre les essais de mot de passe active) : métriques, logs et traces. Sans TLS : à
réserver au réseau local, jamais redirigé depuis Internet. Pour le garder sur la boucle locale :
`scripts/install.sh --consoles-bind 127.0.0.1`, puis `ssh -L 3000:127.0.0.1:3000 <serveur>` depuis un poste.

**Ancienne pile Kibana / Filebeat** (installations antérieures) : `scripts/install.sh` retire ses conteneurs et
`observability-setup` ses comptes Elasticsearch. Ses données restent : `scripts/elastic-logs-cleanup.sh` en fait
l'inventaire (taille récupérable), `--apply` supprime les anciens logs (`logs-mam-*`) et les index `.kibana*`
après confirmation, sans toucher à l'index de recherche des médias ; le volume `mam_filebeatdata` (positions de
lecture de Filebeat, quelques Ko) se supprime avec `docker volume rm mam_filebeatdata`.

**Tableaux de bord** (10, dossier Theia) :

- Les annotations rouges « Alertes Theia » (alertes en cours sur les graphiques) sont **désactivées par défaut**
  sur tous les tableaux de bord : le bouton « Alertes Theia » en haut de chaque tableau les affiche. La liste des
  alertes reste dans Grafana → Alertes (`component=mam`).
- Les panneaux « Dérivés en échec » (vue d'ensemble, FFmpeg) suivent la page Jobs : un job retiré par
  « Supprimer le job » n'est plus compté (métrique `mam_derivatives`, hors jobs retirés). Le compteur baisse dans la
  minute qui suit (collecte toutes les 30 s, état relu au plus toutes les `METRICS_STATE_TTL` = 15 s) et retombe
  à 0 quand le dernier job en échec est retiré.
- Après une mise à jour, Grafana relit les fichiers des tableaux de bord seul, en 60 s au plus (aucun
  redémarrage) ; un navigateur déjà ouvert doit recharger la page.

Les notifications d'alerte (e-mail, webhook) se configurent à la main, par un fichier Alertmanager hors du
dépôt (`ALERTMANAGER_CONFIG`). Détails : [« Logs »](observability.md#logs) et
[« Supervision »](observability.md#supervision-grafana).

## 13. Mises à jour et retour arrière

```bash
cd /opt/mam
scripts/backup.sh                                  # 1. sauvegarde de la base (toujours avant une mise à jour)
for s in api indexer transcoder ingest ingest-mxl storage-mounter; do docker tag mam-$s:latest mam-$s:pre-maj 2>/dev/null; done   # 2. images de retour
git pull                                           # 3. nouvelle version (ou copie de l'archive)
scripts/install.sh --yes                           # 4. ajoute les variables nouvelles, reconstruit, redémarre
```

L'API applique les migrations à son démarrage (`alembic upgrade head`). Points d'attention des versions
récentes :

- **MXL activé par défaut** : la première réexécution du script construit l'image d'ingest MXL (20 à 40 min,
  ~10 Go libres requis ; sinon MXL est simplement reporté). `--no-mxl` pour ne pas l'activer ;
- **`MAM_SECRET_KEY`** est ajoutée au `.env` (nouvelle variable) : toute modification de `.env` recrée aussi
  PostgreSQL au `docker compose up -d` (une dizaine de secondes de coupure) ;
- l'ingest avec MXL utilise l'image `mam-ingest-mxl` : l'inclure dans les images de retour (étape 2).

**Passage à PostgreSQL 18 et Valkey** (une seule fois) : `install.sh` s'arrête si les volumes contiennent encore
des données PostgreSQL 16 ou Redis 7.4. Après la sauvegarde (étape 1) : `docker compose down`, puis
`scripts/upgrade-datastores.sh` (dump complet, copie des anciens volumes en `mam_pgdata_pre_upgrade` et
`mam_redisdata_pre_upgrade`, restauration vérifiée dans PostgreSQL 18), puis l'étape 4. Retour arrière :
`docker compose down`, `scripts/upgrade-datastores.sh --rollback` et l'ancienne version.

Pendant une mise à jour :

- les jobs en cours sont repris par la file après `TASK_VISIBILITY_TIMEOUT` ;
- un envoi Send to interrompu recommence depuis le début.

Préférer un moment sans envoi ni transcodage actif : page Jobs, ou
`docker ps --filter label=mam.ffmpeg-job`.

**Retour arrière** :

1. Si la mise à jour a appliqué une migration (`alembic current` avant / après), la rétrograder **d'abord**, avec
   la nouvelle image qui la connaît : `docker compose run --rm --no-deps api alembic downgrade <révision d'avant>`.
2. Remettre les anciennes images : `docker tag mam-<s>:pre-maj mam-<s>:latest` pour chaque service, puis
   `docker compose up -d --no-build`.
3. À défaut (migration non réversible), restaurer la sauvegarde de la base (§ 14).

**Disque** : chaque jeu d'images de retour occupe plusieurs Go. Supprimer les anciennes avec
`docker image rm mam-<s>:<tag>`, puis `docker builder prune -f`.

## 14. Sauvegarde et restauration

Ce qu'il faut sauvegarder :

| Donnée | Sauvegarde |
|---|---|
| PostgreSQL (source de vérité) | Paramètres → **Sauvegardes de la base** (planifiées, vers un autre serveur) ; ou `scripts/backup.sh` : dump vérifié, rotation `BACKUP_RETENTION_DAYS` (7) |
| Médias MinIO (originaux importés, dérivés) | `scripts/backup.sh --with-media` (archive du volume `mam_miniodata`, ou du dossier `MINIO_DATA_DIR`) |
| `.env` | **à copier à part** (gestionnaire de secrets) : sans lui, la base et MinIO sont inaccessibles, et sans sa `MAM_SECRET_KEY` le mot de passe du compte de service AD/LDAP (chiffré en base) est à ressaisir |
| Fichiers des stockages SMB/NFS | ceux du NAS (Theia ne les modifie jamais) |
| Elasticsearch, Redis | **inutile** : l'index se reconstruit depuis PostgreSQL (`reindex`) ; Redis garde ses files sur disque (AOF, chaque seconde) et le travail perdu est remis en file depuis PostgreSQL. Une copie restaurée serait plus ancienne que la base, donc fausse |

**Depuis l'interface (recommandé)** : Paramètres → **Sauvegardes de la base** (administrateurs).

- **Quand** : certains jours à heure fixe (tous les jours à 02:30 par défaut), ou toutes les 1 à 12 h ; **Sauvegarder
  maintenant** pour une copie immédiate. Un créneau manqué (machine en veille) est rattrapé une fois au retour ; un échec est
  retenté 3 fois, à 10 minutes d'intervalle.
- **Où** : un dossier d'un **stockage SMB ou NFS** en lecture et écriture (page Stockages), ou une **destination SFTP, FTPS,
  FTP ou S3** de Paramètres → Destinations (à tester là-bas). Le dossier choisi sur un stockage n'est jamais indexé comme média.
- **Copie locale** : activée par défaut (case à décocher), aux mêmes horaires, en plus de la réplique et de la destination
  ci-dessus. `/srv/DB_PGSQL/BACKUP` sur le serveur de la base (nœud `mam.data` en Swarm, service `db-backup`), créé au
  déploiement et lisible avec `sudo` ; autre emplacement : `DB_BACKUP_HOST_ROOT`. Une panne du disque de ce serveur emporte la
  base et ces copies : gardez la réplique, ou ajoutez une destination ailleurs.
- **Quoi** : dump complet compressé (`pg_dump -Fc`), relu en entier avant d'être déposé sous son nom final
  (`theia-base-<date>-<id>.dump`). Les médias et `MAM_SECRET_KEY` n'y sont pas : garder la clé à part.
- **Rotation** : les N dernières sauvegardes planifiées sont gardées (14 par défaut). Celles lancées à la main restent jusqu'à
  leur suppression dans l'historique. Theia ne supprime que les fichiers qu'il a écrits.
  Stockage ou destination retiré de Theia entre-temps : la sauvegarde sort de la liste, son fichier reste sur place (signalé dans
  les journaux).
- Exécution par le service transcoder (il a les montages) ; copie locale en Swarm : service `db-backup`. Alertes : dernière sauvegarde en échec, créneau en retard de 2 h.

**Avec le script** (seul moyen de sauvegarder aussi les médias MinIO), crontab de l'utilisateur d'exploitation :

```cron
30 2 * * *  cd /opt/mam && scripts/backup.sh                                        >> ~/mam-backups/backup.log 2>&1
45 3 * * 0  cd /opt/mam && scripts/backup.sh --with-media                           >> ~/mam-backups/backup.log 2>&1
30 3 * * *  cd /opt/mam && docker compose exec -T api python -m mam.cli reindex --repair >> ~/mam-backups/reindex.log 2>&1
```

⚠ Copier `~/mam-backups` **hors du serveur** : une sauvegarde sur le même disque ne protège pas d'une panne.

**Récupérer une sauvegarde locale** (sur le serveur de la base ; dossier réservé à Theia, d'où `sudo`) :

```bash
sudo ls -lh /srv/DB_PGSQL/BACKUP                       # sauvegardes présentes
# copier la plus récente dans son dossier personnel, lisible par son compte
F=$(sudo sh -c 'ls -t /srv/DB_PGSQL/BACKUP/*.dump | head -1')
sudo install -o "$(id -un)" -m 600 "$F" ~/
# depuis un autre poste, une fois copiée :
scp 'UTILISATEUR@SERVEUR:theia-base-*.dump' .
```

Le fichier peut ensuite être glissé dans Paramètres → **Sauvegardes de la base** → **Restaurer**, ou donné à `restore.sh`. Il
contient les comptes et les réglages : à garder en lieu sûr.

**Restaurer depuis l'interface** : Paramètres → **Sauvegardes de la base** → **Restaurer** (administrateurs). Bouton
**Restaurer** d'une sauvegarde de la liste, ou fichier `.dump` glissé dans la zone prévue.

1. **Aperçu** : la sauvegarde est restaurée dans une base à part, comparée à la base actuelle. Theia affiche sa date, le nombre
   de médias, comptes, workflows… aujourd'hui et dans la sauvegarde, les médias qui disparaîtraient ou reviendraient, ceux dont
   le fichier n'existe plus. Rien n'est modifié ; un aperçu non confirmé est effacé après 24 h.
2. **Confirmation** : mot de passe et mot « Restaurer ». L'échange prend une à deux secondes, puis tout le monde se reconnecte.
   Les workflows et envois qui étaient en cours dans la sauvegarde sont annulés, jamais rejoués. Les jetons d'API redeviennent
   ceux de la sauvegarde : révoquer à nouveau ceux qui l'ont été depuis.
3. **Retour arrière** : l'ancienne base est gardée ; **Revenir en arrière** la remet en service. Theia ne la supprime jamais
   seul : bouton **Supprimer**, une fois tout vérifié. Prévoir la place d'une seconde base sur le disque du serveur.

Une sauvegarde d'une version antérieure est mise à niveau ; celle d'une version plus récente est refusée. Un fichier déposé qui
contient autre chose que les tables de Theia (fonctions, déclencheurs…) est refusé.

**Restaurer avec le script**, si Theia ne démarre plus (fichier `mam-pg-<date>.dump` du script, ou `theia-base-….dump` de l'interface) :

```bash
scripts/restore.sh --list              # sauvegardes présentes sur ce serveur
scripts/restore.sh --test FICHIER      # essai dans une base jetable : à faire régulièrement, sans aucun risque
scripts/restore.sh FICHIER             # restaure (sudo inutile)
docker compose exec api python -m mam.cli reindex
```

La sauvegarde est relue en entier, puis restaurée dans une base neuve pendant que Theia tourne ; elle ne remplace l'actuelle
qu'une fois complète. Un fichier abîmé ou une coupure en route ne change donc rien. L'ancienne base est gardée à côté
(`mam_avant_<date>`) : la commande qui la supprime est affichée à la fin. Pour revenir en arrière, services arrêtés :
renommer les deux bases dans l'autre sens (`alter database … rename to …`).

Médias (si nécessaire), services arrêtés :
`docker run --rm -v mam_miniodata:/data -v ~/mam-backups:/b alpine sh -c 'tar xzf /b/mam-media-<date>.tar.gz -C /data'`

## 15. Secrets

- Ils sont uniquement dans `.env` (droits 600) et dans `secrets/` (dossier 700), ignorés par Git. Ils ne doivent jamais apparaître dans le dépôt,
  les logs, les tickets ou la documentation.
- Les mots de passe des utilisateurs de Theia sont hachés en base. Les tokens d'API sont affichés une seule fois,
  hachés, révocables et expirent.
- **Rotation** :
  - `LAUNCHER_TOKEN`, `MOUNTER_TOKEN` : changer la valeur, puis `docker compose up -d`.
  - `MAM_SECRET_KEY` (chiffrement des secrets saisis dans l'interface : mot de passe du compte de service AD/LDAP) :
    générée par `scripts/install.sh`. Après une rotation (`.env`, puis `docker compose up -d api indexer`), ces secrets
    deviennent illisibles : l'écran Annuaire AD/LDAP le signale ; saisir de nouveau le mot de passe du compte de
    service. Ne pas la perdre : une sauvegarde de la base sans cette clé ne permet pas de relire ces secrets.
  - `POSTGRES_PASSWORD` : la variable ne sert qu'à l'initialisation du volume. Changer d'abord le mot de passe
    dans la base (`docker compose exec postgres psql -U mam -c "\password mam"`), puis `POSTGRES_PASSWORD` et
    `DATABASE_URL` dans `.env`, puis `docker compose up -d`.
  - `ES_PASSWORD` : `docker compose exec elasticsearch bin/elasticsearch-reset-password -u elastic -i`, puis `.env`
    et `up -d`.
  - `S3_SECRET_KEY` : compte racine MinIO, lu à son démarrage. Changer `.env`, puis
    `docker compose up -d minio api indexer transcoder ingest`.
  - Comptes de supervision : relancer `observability-setup` après modification (les logs n'ont pas de compte).
  - **Administrateur Grafana** : `scripts/install.sh --reset-grafana-credentials` (nom et mot de passe saisis,
    masqués et confirmés ; sans terminal : `--yes --grafana-password-file FICHIER`). Grafana n'applique le compte de
    `.env` / `secrets/` qu'à sa première initialisation : le script change ensuite les identifiants par l'API de
    Grafana, avec les anciens, puis vérifie la connexion ; en cas d'échec, les anciens sont conservés.
  - **Tableau de bord Traefik** (production) : `scripts/install.sh --reset-traefik-credentials` (nom et mot de passe
    saisis, masqués et confirmés ; sans terminal : `--yes --traefik-user NOM --traefik-password-file FICHIER`), ou
    `scripts/swarm.sh dashboard-password [--user NOM] [--password-file FICHIER]` puis `scripts/swarm.sh deploy prod`.
    Mot de passe dans `secrets/traefik_dashboard_password` (0600) ; Traefik ne reçoit que son empreinte.
    Mot de passe perdu (anciens identifiants inconnus) : écrire le nouveau dans `secrets/grafana_admin_password`
    puis `docker compose exec -T grafana grafana cli admin reset-admin-password --password-from-stdin
    < secrets/grafana_admin_password`.
  - Installations antérieures : le script déplace `GRAFANA_ADMIN_PASSWORD` de `.env` vers
    `secrets/grafana_admin_password`, sans changer les identifiants.
- Swarm : secrets Swarm et rotation dans [deployment.md, § 8](deployment.md).

## 16. Dépannage

| Symptôme | Cause probable | Action |
|---|---|---|
| Après un reboot, l'API redémarre en boucle (`Child process … died`, `PermissionError … /run/mam-metrics/counter_….db`) | ancienne version : tmpfs des métriques remonté en 755 root au redémarrage du conteneur | corrigé (`docker-compose.yml` : `uid=10001,gid=10001,mode=0700`) ; mettre à jour puis `docker compose up -d --no-deps api`. Dépannage immédiat : `docker compose up -d --force-recreate --no-deps api` |
| `LAUNCHER_TOKEN manquant dans .env` | `.env` absent ou incomplet | `scripts/install.sh` (ajoute les variables manquantes) |
| api redémarre en boucle | base pas prête, migration en échec, MinIO injoignable | `docker compose logs api` ; `curl …/ready` |
| `/ready` en 503 | une dépendance ne répond pas | le corps de la réponse nomme la dépendance ; `docker compose ps` |
| recherche « indisponible », résultats en SQL | Elasticsearch arrêté, rouge, ou disque ≥ 95 % (lecture seule) | `docker compose logs elasticsearch` ; `df -h` ; libérer de l'espace, puis `reindex --repair` |
| plus de logs récents dans Grafana | Alloy ou Loki arrêté, ou disque plein | `docker compose ps alloy loki`, `docker compose logs alloy loki` ; libérer de l'espace |
| jobs « en attente » sans fin | places FFmpeg toutes prises, ou lanceur en panne | page Jobs ; `docker ps --filter label=mam.ffmpeg-job` ; `docker compose logs ffmpeg-launcher` (valeur retenue `launcher_ready`) |
| job en échec « délai » ou « mémoire » | ressources par conteneur trop faibles | `FFMPEG_CONTAINER_MEMORY` / `_CPUS`, puis « Relancer » |
| stockage « erreur » : identifiants refusés / serveur injoignable | partage, compte, réseau | message sur la carte ; « Tester » ; `docker compose logs storage-mounter` |
| stockage monté mais dossiers qui ne répondent plus | montage CIFS figé (service de montage recréé) | `docker compose restart storage-mounter` : les montages hérités sont refaits au démarrage |
| `… is not a shared mount` au démarrage de storage-mounter | propagation privée sur `STORAGE_HOST_ROOT` | `sudo mount --make-rshared <point de montage>` (et l'inscrire dans fstab ou une unité systemd) |
| stockage non proposé comme cible d'ingest | stockage `ply`, en lecture seule, ou droits ≠ `rw` | « Droits constatés » sur la carte ; droits de l'UID 10001 sur le partage |
| Send to refusé « Niveaux vidéo (EBU R 103) » | image hors gamut (politique : refus) | voir le **Rapport** ; « Envoyer quand même (format pivot) » si la chaîne l'accepte |
| Send to « droits d'écriture refusés » | stockage `ply` monté en lecture seule, ou partage | monter en écriture ; vérifier les droits constatés |
| « l'api ne devient pas saine » ou « api redémarre en boucle » à l'installation | affichées par le script : extrait des logs, **cause probable** et **remède** (mot de passe de la base, base ou Redis injoignable, migration, mémoire, port, image…) | suivre le remède affiché ; sinon `docker compose logs api` |
| api en échec : « password authentication failed for user "mam" » | mot de passe du `.env` différent de celui de la base (fixé à la création du volume `pgdata`) | `scripts/pg-password.sh` (aligne la base sur `DATABASE_URL`), puis `docker compose up -d` ; ou remettre l'ancien `.env` |
| port 8000 déjà utilisé | autre service sur l'hôte | `scripts/install.sh --api-port 8080` |
| interface injoignable depuis le réseau | pare-feu, ou `MAM_API_BIND=127.0.0.1` | ouvrir le port TCP au réseau local ; vérifier l'override |
| Annuaire : « MAM_SECRET_KEY absente » | variable absente de `.env` (installation ancienne non mise à jour) | `scripts/install.sh` (l'ajoute), ou l'ajouter (`openssl rand -hex 24`) puis `docker compose up -d --no-deps api indexer` |
| Annuaire : « secret illisible avec la MAM_SECRET_KEY actuelle » | clé changée ou `.env` restauré d'une autre machine | ressaisir le mot de passe du compte de service et enregistrer |
| Annuaire : test « connexion refusée » / « ne répond pas » / « nom introuvable » | port, pare-feu, DNS | ouvrir 636 ou 389 vers le contrôleur ; vérifier le nom depuis le serveur (`getent hosts NOM`) |
| Annuaire : « certificat du serveur refusé » / « ne correspond pas au nom » | autorité interne inconnue, certificat incomplet, adresse IP au lieu du nom | coller le certificat PEM de l'autorité ; saisir le nom DNS du certificat |
| Comptes de l'annuaire : connexion « annuaire injoignable » (503) | contrôleur injoignable depuis l'api | se connecter avec un administrateur local ; `docker compose logs api` ; tester depuis l'écran Annuaire |
| Synchronisation « Terminée avec des erreurs » | identifiant déjà pris par un compte local, attribut absent, seuil de protection atteint | détail par compte sur l'écran Annuaire ; corriger dans l'annuaire, le filtre, ou relever le seuil |
| « MXL non activé pour cette exécution » à l'installation | moins de `MXL_MIN_FREE_GB` (10) Go libres | libérer de l'espace (ou agrandir `/`, § 1), relancer `scripts/install.sh` |
| MXL « indisponible » sur la page Ingest | image d'ingest sans SDK, ou `MXL_DOMAIN` vide | `docker compose exec ingest gst-inspect-1.0 --exists mxlsrc` ; relancer `scripts/install.sh` (sans `--no-mxl`) |
| aucun flux MXL listé | aucune application MXL sur ce serveur, autre domaine, ou fichiers illisibles par l'UID 10001 | page MXL : domaines trouvés et domaine actif ; droits des fichiers de l'application |
| page MXL : « supprimé sur l'hôte » | racine `/dev/shm/mxl` effacée (systemd RemoveIPC d'un dossier d'utilisateur, ou suppression manuelle) après le démarrage | `sudo chown root: /dev/shm/mxl` si le dossier existe, puis `docker compose up -d --no-deps --force-recreate api ingest` |
| page MXL : changement « En attente » qui dure | service d'ingest arrêté ou injoignable | `docker compose ps ingest` ; le domaine sera appliqué à son redémarrage |

Diagnostic général :

- `docker compose ps` ;
- `docker compose logs --since 10m <service>` ;
- page **Activité** de l'interface (journal d'audit) ;
- Grafana, tableau de bord « Theia — Logs » (filtre Niveau : error, critical) ;
- Grafana, vue d'ensemble.

## 17. Récapitulatif des points à configurer à la main

| Point | Pourquoi ce n'est pas automatisé |
|---|---|
| Installer Docker Engine et Compose (≥ 26 / ≥ 2.24.4) | dépend de la distribution ; modification système |
| Modules noyau `cifs` / `nfs`, propagation shared | modification système (souvent déjà en place) |
| Pare-feu : port TCP de l'interface, plage UDP SRT éventuelle | décision d'exploitation ; jamais modifié par le script |
| TLS / exposition Internet | non fourni sous Compose ; Swarm en production (`--https`, ou réponse « 2 » à la première question) : Traefik, certificat auto-signé automatique ou fourni ; ne pas exposer les ports HTTP en clair |
| Compte administrateur initial | page `#/setup` dans le navigateur ; aucun compte par défaut |
| Stockages SMB/NFS, utilisation `ply`, surveillance | menu Stockage (les identifiants ne vont dans aucun fichier) |
| Exports NFS / droits SMB pour l'UID 10001 | côté serveur de fichiers |
| Watch folder sur un dossier local | non pris en charge : partager le dossier en SMB/NFS |
| GPU NVIDIA (NVENC) | `nvidia-container-toolkit` sur l'hôte |
| Annuaire AD/LDAP : compte de service, flux 636/389 vers les contrôleurs, certificat de l'autorité | côté annuaire et pare-feu ; configuration dans l'écran Annuaire AD/LDAP |
| Application MXL écrivant dans le domaine (`/dev/shm/mxl`), droits de lecture pour l'UID 10001 | logiciel de production tiers, hors Theia |
| Destination et horaire des sauvegardes de la base | Paramètres → Sauvegardes de la base ; médias MinIO : crontab et `scripts/backup.sh --with-media` |
| Conservation de `.env` | gestionnaire de secrets de l'exploitant |
| Notifications d'alertes | récepteurs Alertmanager (secrets hors dépôt) |
