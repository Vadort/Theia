# Déploiement de Theia — Docker Swarm

La cible de déploiement est **Docker Swarm** (un ou plusieurs nœuds). **Docker Compose** est fourni pour le
développement local et les installations sur un seul serveur (`docker-compose*.yml`, chapitre 12) ; installation
sur un seul serveur avec `scripts/install.sh` : [installation.md](installation.md).

Fichiers : `deploy/swarm/` (piles), `deploy/monitoring/` et `deploy/logs/` (configurations communes), script
d'exploitation `scripts/swarm.sh`.

## 0. État de vérification

| Élément | État | Comment |
|---|---|---|
| Fichiers de pile (commune, logs, supervision, local, prod) | **validés par Docker** | `scripts/swarm.sh render local|prod` (`docker stack config`, Docker 29) ; `tests/test_deploy_files.py` (placement, ressources, secrets, ports, socket Docker, limite FFmpeg) |
| **Déploiement réel sur un Swarm** | **non testé** | aucun environnement Swarm disponible pour l'essai (serveur de production en Compose, disque insuffisant pour un Swarm isolé à côté) ; à valider sur un environnement de test avant la migration (chapitre 6) |
| Configurations Prometheus / Loki / Alloy / Grafana | testées | `tests/test_monitoring.py`, `tests/test_logs_stack.py` ; tableaux de bord et alertes communs à Compose (déjà en production) |
| Lecture des secrets par fichier (`*_FILE`) | testée | `tests/test_secretfiles.py` |
| HTTPS (Traefik, `stack.prod.yml`) | rendu validé ; certificat réel non testé | dépend de votre DNS et de votre certificat |
| Multi-nœuds (overlay chiffré, registre) | **non testé** (un seul serveur disponible) | procédure standard Docker, chapitre 4 |
| Annuaire AD/LDAP (secret `mam_secret_key`) | rendu validé ; synchronisation testée hors Swarm | OpenLDAP réel en LDAPS/StartTLS (`tests/test_ldap_real.py`, e2e) ; sous Swarm, seule la lecture du secret par fichier est testée |
| Ingest MXL | **non pris en charge** par les piles Swarm | voir chapitre 10 |

## 1. Architecture

```
                      ┌──────────── nœud « data » (mam.data=true) ────────────┐
   navigateur ──►     │ postgres  redis  minio  elasticsearch                 │   volumes LOCAUX
   (HTTP/HTTPS)       │ prometheus  grafana  alertmanager                     │
        │             └───────────────────────────────────────────────────────┘
        ▼                              ▲ réseau overlay mam-backend (attachable)
 maillage de routage  ┌──────────── nœud « media » (mam.media=true) ──────────┐
 (local : :8000…)     │ api  indexer  transcoder  ffmpeg-launcher  ingest      │
 ou Traefik (prod)    │ storage-mounter (Compose, hors Swarm)                  │
                      │ conteneurs FFmpeg dédiés (≤ 8, créés par le lanceur)   │   SRT 9000-9003/udp (host)
                      └───────────────────────────────────────────────────────┘
   tous les nœuds : cadvisor, node-exporter, alloy (mode global)
   placement libre : search-sync, jaeger, exporters ; loki : nœud fixe (MAM_LOKI_NODE, défaut un manager)
```

Un seul serveur peut porter les deux étiquettes (configuration actuelle).

| Service | Image | Placement | Volumes | Exposition | Réplicas |
|---|---|---|---|---|---|
| postgres, redis, minio, elasticsearch | officielles, épinglées | `mam.data` | locaux | aucune | 1 |
| api | `mam-runtime` | `mam.media` | montages SMB/NFS (ro) | local : `:8000` (maillage) ; prod : Traefik | `API_REPLICAS` |
| indexer | `mam-media` | `mam.media` | montages SMB/NFS (ro) | — | `INDEXER_REPLICAS` |
| transcoder | `mam-media` | `mam.media` | `mam-ffmpeg-work`, montages (ro) | — | `TRANSCODER_REPLICAS` |
| ffmpeg-launcher | `mam-runtime` | `mam.media` | socket Docker | — | 1 |
| ingest | `mam-media` | `mam.media` | `mam_ingestwork`, montages (rw) | 9000-9003/udp, mode host | 1 |
| search-sync | `mam-runtime` | libre | — | — | 1 |
| storage-mounter | `mam-mounter` | nœud média, **Compose** | montages (rshared) | — | 1 |
| loki, alloy | grafana/loki 3.5.5, grafana/alloy v1.10.2 | `MAM_LOKI_NODE` / global | `lokidata`, `alloydata` | aucun (consultés dans Grafana) | 1 / global |
| prometheus, alertmanager, grafana | officielles | `mam.data` | locaux | Grafana : local `:3000` ; prod Traefik | 1 |
| jaeger, exporters | officielles | libre | — | aucune | 1 |
| cadvisor, node-exporter | officielles | global | lecture seule de l'hôte | aucune | global |
| traefik (prod) | `traefik:v3.5.4` | manager | socket (ro) | 80/443, mode host | 1 |

**Découverte de services** : DNS de Swarm sur l'overlay `mam-backend` (`postgres`, `minio`, `ffmpeg-launcher`…, VIP
par service) ; Prometheus découvre chaque réplica par `tasks.mam_<service>`. **Swarm ignore `build`, `depends_on`
et `container_name`** : les images sont construites à l'avance et les services réessaient seuls (politique de
redémarrage `any`) tant que leurs dépendances ne répondent pas.

**Fichiers de la pile** :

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

## 2. Stockage et affinité de nœud (à lire avant tout déploiement)

| Donnée | Où | Exigence |
|---|---|---|
| **Originaux, vignettes, proxys, pivots** | MinIO, volume `mam_miniodata` | nœud `mam.data` ; sauvegarde (chapitre 9). Pour la haute disponibilité : MinIO distribué ou S3 externe (`S3_ENDPOINT_URL`) — non fourni |
| Base (source de vérité) | PostgreSQL, `mam_pgdata` | nœud `mam.data` ; dump quotidien |
| Index de recherche | Elasticsearch, `mam_esdata` | reconstructible (`scripts/swarm.sh reindex`) |
| Files de tâches | Redis (AOF), `mam_redisdata` | perte tolérée (rattrapage depuis PostgreSQL) |
| Travail FFmpeg | `mam-ffmpeg-work` | **local au nœud média**, partagé par le transcoder et les conteneurs FFmpeg |
| Enregistrements d'ingest en cours | `mam_ingestwork` | **local au nœud média**, lu par les jobs de proxy en direct |
| Stockages SMB/NFS déclarés dans Theia | `MAM_STORAGE_ROOT` (`/srv/mam/storages`) | montés **sur le nœud média** par storage-mounter, vus par api, indexer, transcoder et ingest (propagation des montages) |

Conséquences :
- Les volumes Docker sont **locaux à un nœud** : chaque service à volume est épinglé par contrainte de placement.
  Si son nœud tombe, le service attend son retour (pas de bascule automatique). **Aucun stockage partagé n'est
  requis** dans cette configuration ; un stockage partagé (NFS, Ceph…) ne serait utile que pour déplacer ces
  services librement, et n'est pas fourni.
- Tout ce qui touche aux fichiers de médias (API, indexer, transcoder, lanceur, ingest, storage-mounter) tourne
  sur **le même nœud média**. On peut y augmenter les réplicas de l'API, de l'indexer et du transcoder ;
  répartir FFmpeg sur plusieurs nœuds demanderait d'échanger les fichiers par S3 plutôt que par volume local
  (évolution possible, non faite).
- Migration depuis Compose : les volumes ont **les mêmes noms** (`mam_pgdata`, `mam_miniodata`, `mam_esdata`,
  `mam_redisdata`, `mam-ffmpeg-work`, `mam_ingestwork`) ; déployée sur le même serveur, la pile Swarm reprend les
  données existantes (chapitre 6).

## 3. Jobs FFmpeg dans Swarm

- Chaque job (vignette, proxy H.264, pivot, proxy en direct) s'exécute dans un **conteneur dédié** créé par
  `ffmpeg-launcher` via le socket Docker de son nœud : image fixe (`MAM_IMAGE_MEDIA`), **sans réseau**, non root,
  système de fichiers en lecture seule, aucune capacité, limites `FFMPEG_CONTAINER_CPUS`, `FFMPEG_CONTAINER_MEMORY`
  et `FFMPEG_CONTAINER_PIDS`, seul le sous-dossier du job monté.
- **Supprimé à la fin** du job (succès, échec ou délai dépassé), au redémarrage du lanceur et par un nettoyeur
  périodique ; le statut et les logs du job restent dans PostgreSQL et Elasticsearch.
- **8 au maximum, toujours** : limite globale dans Redis (baux renouvelés), partagée par tous les workers et
  réplicas ; `FFMPEG_MAX_CONTAINERS` peut la réduire, jamais la dépasser. Les jobs en trop attendent dans la file.
- Pourquoi pas un service Swarm par job : la création d'un service par job (mode `replicated-job`) ajoute
  plusieurs secondes de planification, n'offre pas le nettoyage ni la remontée d'erreur directe, et imposerait
  d'échanger les fichiers par S3. Le lanceur existant, testé en production, est conservé sur le nœud média.
- Dimensionnement : `FFMPEG_MAX_CONTAINERS × FFMPEG_CONTAINER_CPUS/MEMORY` doit tenir sur le nœud média en plus
  des services (le lanceur borne aussi la limite effective à 80 % de la mémoire et 100 % des CPU du nœud).

## 4. Prérequis et initialisation du cluster

- Docker Engine ≥ 25 sur chaque nœud (testé : 29.1) ; `openssl`, `git`, `curl` sur le nœud manager.
- Entre nœuds (pare-feu, réseau privé) : **2377/tcp** (gestion), **7946/tcp+udp** (découverte), **4789/udp**
  (overlay VXLAN) ; en production, overlay chiffré (IPsec, protocole ESP). Ne jamais exposer 2377 sur Internet.
- Modules noyau `cifs` et `nfs` sur le nœud média (stockages SMB/NFS).
- Ressources minimales, un nœud tout-en-un avec logs et supervision : 4 CPU, 8 Go de RAM, 30 Go de disque.

```bash
docker swarm init --advertise-addr <IP_PRIVÉE_DU_MANAGER>      # premier nœud (manager)
docker swarm join-token worker                                  # commande à lancer sur les autres nœuds
scripts/swarm.sh label <NŒUD> data media                        # un nœud tout-en-un ; sinon un nœud par rôle
docker node ls && docker node inspect <NŒUD> --format '{{.Spec.Labels}}'
sudo mkdir -p /srv/mam/storages                                 # nœud média : racine des montages SMB/NFS
stat -c %g /var/run/docker.sock                                 # → DOCKER_GID dans deploy/swarm/<env>.env
```

Plusieurs nœuds : un **registre** joignable par tous est nécessaire (`MAM_REGISTRY` ; `scripts/swarm.sh build`
pousse les images), car les images ne sont pas construites sur place.

## 5. Premier déploiement

**Le plus simple** : sur un nœud manager, `scripts/install.sh --swarm` (options `--replicas N`,
`--worker-replicas N`, `--profile station`, `--api-port`…) enchaîne les étapes ci-dessous pour un déploiement
`local` (sans TLS) : étiquettes (nœud unique), `mam.env`, réglages du cluster dans `deploy/swarm/local.override.env`,
`build`, `secrets` (repris du `.env` d'une installation Compose existante), `deploy local`, `mounter`, `setup`,
`verify`. Le script le propose aussi de lui-même quand il détecte un cluster Swarm. Production (HTTPS) : étapes
manuelles ci-dessous.

```bash
cp deploy/swarm/mam.env.example deploy/swarm/mam.env           # réglages non secrets de l'application
cp deploy/swarm/production.env.example deploy/swarm/production.env   # prod : hôtes, réplicas, ressources
scripts/swarm.sh build                                          # images mam-runtime / mam-media / mam-mounter:<commit>
sudo -E scripts/swarm.sh secrets                                # secrets aléatoires (et /etc/mam/secrets pour storage-mounter)
scripts/swarm.sh tls fullchain.pem privkey.pem                  # prod seulement : certificat HTTPS
scripts/swarm.sh deploy local                                   # ou : deploy prod   (options --no-logs, --no-monitoring)
scripts/swarm.sh mounter                                        # sur le nœud média : montage SMB/NFS
scripts/swarm.sh setup                                          # compte de supervision Elasticsearch, rôle PostgreSQL
                                                                # pg_monitor ; retire les anciens comptes Kibana/Filebeat
scripts/swarm.sh verify http://<IP_DU_NŒUD>:8000                # réplicas, /ready, conteneurs FFmpeg ≤ 8
```

Puis ouvrir `http://<IP_DU_NŒUD>:8000/` (local) ou `https://MAM_HOST/` (prod) et **créer immédiatement le premier
administrateur** (page de configuration initiale, ouverte tant qu'aucun administrateur n'existe). Accès :

| | Local (`stack.local*.yml`) | Production (`stack.prod*.yml`) |
|---|---|---|
| Theia | `http://IP:8000` (tous les nœuds, maillage de routage) | `https://MAM_HOST` |
| Grafana (compte `GRAFANA_ADMIN_USER`, défaut `admin` ; secret `mam_grafana_admin_password`) | `http://IP:3000` | `https://GRAFANA_HOST` |
| Logs (Grafana, tableau de bord « Theia — Logs ») | `http://IP:3000/d/mam-logs` | `https://GRAFANA_HOST/d/mam-logs` |
| Ingest SRT | `srt://IP_NŒUD_MÉDIA:9000…9003` (UDP, mode host) | idem |

Aucun tunnel ni port-forward. L'ouverture de ces ports au réseau, et a fortiori à Internet, est une décision
d'exploitation (pare-feu) à valider explicitement. Les mots de passe se lisent seulement là où ils ont été
générés : `secrets --from-env` permet de les fournir depuis un fichier sûr ; un secret Swarm ne se relit pas.

## 6. Migration depuis la pile Compose actuelle (même serveur)

1. Sauvegarde : `scripts/backup.sh --with-media` (et copie hors du serveur).
2. Secrets **identiques** à ceux des données existantes : `sudo -E scripts/swarm.sh secrets --from-env ~/mam/.env`.
3. `docker compose down` (sans `-v` : les volumes sont conservés).
4. `docker swarm init`, étiquettes, `build`, `deploy local`, `mounter`, `verify` (chapitre 5). Les volumes
   `mam_*` sont repris tels quels ; `setup` n'est pas nécessaire (comptes déjà créés), sauf ajout des logs ou de la
   supervision.
5. Retour arrière : `scripts/swarm.sh rm`, puis `docker compose up -d` (mêmes volumes) ; `docker swarm leave --force`.

## 7. Mises à jour et retour arrière

```bash
git pull && scripts/swarm.sh build                  # nouveau tag = commit
scripts/swarm.sh secrets                            # crée les secrets apparus depuis (ex. mam_secret_key), sans toucher aux autres
scripts/swarm.sh migrate                            # migrations Alembic (job ponctuel) AVANT la mise à jour
scripts/swarm.sh deploy prod                        # mise à jour progressive (une tâche à la fois)
docker service rollback mam_api                     # retour à la version précédente d'un service
MAM_TAG=<ancien_commit> scripts/swarm.sh deploy prod   # ou redéploiement complet d'une version antérieure
```

- Services sans état (api, indexer, search-sync, transcoder) : `order: start-first`, retour arrière automatique si
  la nouvelle tâche n'est pas saine pendant 30 s (`failure_action: rollback`).
- Services à volume (bases, lanceur, ingest) : `order: stop-first` (jamais deux écrivains sur un volume local).
- Arrêt propre : `stop_grace_period` (transcoder 120 s, ingest 120 s, indexer 90 s) ; une tâche interrompue est
  reprise par la file (`TASK_VISIBILITY_TIMEOUT`) et le rattrapage depuis PostgreSQL.
- Configurations (Prometheus, Loki, Alloy, Grafana, alertes) : configs Swarm immuables, renommées à chaque changement
  de contenu (`MAM_CONFIG_VERSION`, empreinte calculée par le script) : un `deploy` suffit.
- Une migration irréversible (suppression de colonne…) se prépare avec un dump préalable (chapitre 9).

## 8. Secrets : création et rotation

| Secret Swarm | Utilisé par |
|---|---|
| `mam_postgres_password`, `mam_database_url` | PostgreSQL ; application, storage-mounter, jobs |
| `mam_s3_access_key`, `mam_s3_secret_key` | MinIO ; application |
| `mam_es_password` | Elasticsearch (`elastic`) ; application, setup |
| `mam_launcher_token`, `mam_mounter_token` | transcoder ↔ lanceur ; API ↔ storage-mounter |
| `mam_secret_key` | API, indexer : chiffrement des secrets saisis dans l'interface (mot de passe du compte de service AD/LDAP, conservé chiffré en base) |
| `mam_grafana_admin_password`, `mam_es_monitor_password`, `mam_pg_monitor_password` | Grafana, exporters, setup |
| `mam_tls_cert`, `mam_tls_key` | Traefik (prod) |

Les services lisent `/run/secrets/<nom>` (variables `*_FILE` ; `mam/secretfiles.py` pour l'application) : aucune
valeur n'apparaît dans `docker service inspect`. **Rotation** (un secret Swarm est immuable) :

```bash
printf '%s' "<nouvelle valeur>" | docker secret create mam_launcher_token_v2 -
echo 'MAM_SECRET_LAUNCHER_TOKEN=mam_launcher_token_v2' >> deploy/swarm/production.env
scripts/swarm.sh deploy prod                        # les services concernés redémarrent avec le nouveau secret
docker secret rm mam_launcher_token                 # une fois plus aucun service ne l'utilise
```

Pour un mot de passe de base (PostgreSQL, Elasticsearch, MinIO), changer **d'abord** le mot de passe dans le
service (`ALTER ROLE mam PASSWORD …`, API de sécurité Elasticsearch, `mc admin`), puis faire tourner le secret
(et `mam_database_url`, et `/etc/mam/secrets/database_url` du nœud média). Certificat TLS : `scripts/swarm.sh tls
cert key _2026`, puis `MAM_SECRET_TLS_CERT=mam_tls_cert_2026`, `MAM_SECRET_TLS_KEY=mam_tls_key_2026`, `deploy`.

`mam_secret_key` : après une rotation (`MAM_SECRET_SECRET_KEY=mam_secret_key_v2`, `deploy`), le mot de passe du
compte de service AD/LDAP chiffré avec l'ancienne clé devient illisible ; l'écran Annuaire AD/LDAP le signale :
le ressaisir. Une migration depuis Compose (`scripts/swarm.sh secrets --from-env .env`) reprend `MAM_SECRET_KEY`
du `.env` : le mot de passe enregistré reste lisible.

## 9. Sauvegarde et restauration

`scripts/swarm.sh backup [--with-media]` (= `scripts/backup.sh`), **sur le nœud data** : dump PostgreSQL vérifié
(`pg_restore --list`) depuis le conteneur `mam_postgres`, archive du volume `mam_miniodata` avec `--with-media`,
rotation, fichiers 0600 dans `BACKUP_DIR` (`~/mam-backups`). Planification (cron du nœud data) :

```cron
30 2 * * *  cd /opt/mam && scripts/swarm.sh backup              >> ~/mam-backups/backup.log 2>&1
45 3 * * 0  cd /opt/mam && scripts/swarm.sh backup --with-media >> ~/mam-backups/backup.log 2>&1
30 3 * * *  cd /opt/mam && scripts/swarm.sh reindex --repair     >> ~/mam-backups/reindex.log 2>&1
```

La dernière ligne répare chaque nuit l'index de recherche (synchronisations abandonnées pendant une panne
d'Elasticsearch, documents en retard ou orphelins), sans interrompre la recherche.

⚠ Copier `~/mam-backups` hors du serveur. Elasticsearch n'est pas sauvegardé (reconstruit par `reindex`) ; Redis
non plus (rattrapage). Restauration, application arrêtée :

```bash
docker service scale mam_api=0 mam_indexer=0 mam_transcoder=0 mam_search-sync=0 mam_ingest=0
PG=$(docker ps -q --filter label=com.docker.swarm.service.name=mam_postgres)
docker exec -i "$PG" sh -c 'pg_restore -U mam -d mam --clean --if-exists' < ~/mam-backups/mam-pg-<date>.dump
# médias : docker run --rm -v mam_miniodata:/data -v ~/mam-backups:/b alpine tar xzf /b/mam-media-<date>.tar.gz -C /data
scripts/swarm.sh deploy prod && scripts/swarm.sh reindex
```

Tester la restauration régulièrement dans une base jetable (`docker run --rm postgres:16-alpine` + `pg_restore`).

## 10. Supervision, logs, routage

- **Grafana** (`stack.monitoring.yml`) : 10 tableaux de bord et 28 alertes communs à Compose ([observability.md](observability.md#supervision-grafana)) ; annotations « Alertes Theia » désactivées par défaut sur les graphiques (bouton en haut de
  chaque tableau) ; Prometheus découvre chaque réplica ; cAdvisor et node-exporter sur chaque nœud ; liens vers
  les logs (Loki) et les traces (Jaeger, consultées dans Grafana). Notifications : `MAM_ALERTMANAGER_CONFIG`
  (fichier hors dépôt) ; seuils : `MAM_RULES_THRESHOLDS`.
- **Logs** (`stack.logs.yml`) : Alloy sur chaque nœud → Loki (rétention `LOGS_RETENTION_DAYS`, volume local du
  nœud `MAM_LOKI_NODE`) ; conteneurs de la pile et conteneurs FFmpeg ; label `service` = nom du service sans le
  préfixe `mam_`, label `node` = nœud. Consultation : Grafana, tableau de bord « Theia — Logs ». Aucun secret.
  Anciens secrets Kibana/Filebeat (`mam_kibana_*`, `mam_filebeat_password`, `mam_grafana_es_password`) : inutilisés,
  à retirer avec `docker secret rm` une fois la pile mise à jour.
- **Annuaire AD/LDAP** : configuré dans l'interface (aucun fichier de pile à modifier) ; les tâches `mam_api`
  (connexion des comptes de l'annuaire) et `mam_indexer` (synchronisation, une seule à la fois quel que soit le
  nombre de réplicas : verrou Redis) doivent joindre les contrôleurs de domaine en **636/tcp (LDAPS)** ou
  **389/tcp (StartTLS)** depuis le nœud média.
- **Ingest MXL** : non couvert par les piles Swarm (le service `ingest` y utilise l'image `media`, sans SDK MXL ni
  domaine). MXL partage des flux en mémoire sur **un** serveur ; sous Swarm, il faudrait construire l'image
  `media-mxl`, monter le domaine du nœud média sur `/mxl` et y contraindre l'ingest. Installation actuelle :
  Compose (`scripts/install.sh`, MXL activé par défaut). Le protocole est affiché « indisponible » sans SDK.
- **Routage** : local, maillage de routage Swarm (port publié sur tous les nœuds) ; production, **Traefik** (seul
  point d'entrée, HTTP → HTTPS, TLS ≥ 1.2, délais de 1 h pour les dépôts volumineux, en-têtes transmis à l'API
  `--proxy-headers`). Let's Encrypt n'est pas configuré : certificat fourni (`scripts/swarm.sh tls`).

## 11. Montée en charge

```bash
docker service scale mam_api=3 mam_indexer=2 mam_transcoder=3     # nœud média ; ou API_REPLICAS… puis deploy
```

- Transcoder : plus de réplicas = plus de fils demandeurs, mais **jamais plus de 8** conteneurs FFmpeg au total ;
  augmenter `FFMPEG_MAX_CONTAINERS` (≤ 8) et les ressources du nœud média.
- Ressources : variables `*_CPUS` / `*_MEMORY` de `deploy/swarm/<env>.env` (limites `deploy.resources`).
- Pas de mise à l'échelle automatique dans Swarm : mise à l'échelle manuelle ou par script.

## 12. Développement local avec Docker Compose

```bash
cp .env.example .env               # valeurs de développement
docker compose up -d --build       # http://localhost:8000
docker compose -f docker-compose.yml -f docker-compose.logs.yml -f docker-compose.monitoring.yml up -d   # + logs, Grafana
scripts/verify_stack.sh            # migrations, parcours import → vignette/proxy, Redis, rendu des piles Swarm
```

Même image, mêmes configurations de supervision et de logs ; secrets en variables d'environnement (`.env`).

## 13. Retrait, dépannage, sécurité

**Retrait** : `scripts/swarm.sh rm` retire la pile et storage-mounter ; **volumes, secrets et configs sont
conservés**. Suppression définitive des données (irréversible, après sauvegarde) : `docker volume rm mam_pgdata
mam_miniodata mam_esdata mam_redisdata …` sur chaque nœud, `docker secret rm $(docker secret ls -q --filter label=mam=true)`,
puis `docker swarm leave --force`.

| Symptôme | Cause probable | Action |
|---|---|---|
| tâche `Pending`, « no suitable node » | étiquette `mam.data` / `mam.media` absente | `scripts/swarm.sh label …` |
| `secret not found` au déploiement | secrets non créés (dont `mam_secret_key` après une mise à jour) | `scripts/swarm.sh secrets` |
| écran Annuaire : « MAM_SECRET_KEY absente » | secret `mam_secret_key` non monté (pile antérieure) | `scripts/swarm.sh secrets`, puis `deploy` |
| comptes de l'annuaire : « annuaire injoignable » | flux 636/389 bloqué depuis le nœud média | pare-feu ; « Tester la connexion » sur l'écran Annuaire |
| `No such image` sur un autre nœud | pas de registre | `MAM_REGISTRY`, `build` (push) |
| api redémarre en boucle au premier démarrage | base pas encore prête | normal quelques secondes ; sinon `docker service logs mam_api` |
| stockage SMB/NFS en erreur | storage-mounter absent ou hors du réseau | `scripts/swarm.sh mounter` sur le nœud média ; `docker logs mam-storage-mounter-1` |
| jobs FFmpeg en attente | 8 conteneurs actifs ou ressources du nœud | tableau « FFmpeg » de Grafana ; `docker ps --filter label=mam.ffmpeg-job` |
| Grafana sans métriques Elasticsearch / PostgreSQL | `setup` non lancé | `scripts/swarm.sh setup` |
| Grafana sans logs | Alloy absent d'un nœud, ou Loki arrêté | `docker service ps mam_alloy mam_loki` |

Diagnostic : `scripts/swarm.sh status`, `docker service ps mam_<service> --no-trunc`, `docker service logs -f mam_<service>`.

**Sécurité** : secrets Swarm (chiffrés dans le journal Raft, montés en mémoire) ; aucun port de données publié ;
seul `ffmpeg-launcher` peut écrire sur le socket Docker (équivalent root sur l'hôte : jeton, aucun port publié,
API restreinte) ; storage-mounter seul avec `CAP_SYS_ADMIN` (hors Swarm) ; cAdvisor, node-exporter, Alloy et
Traefik lisent l'hôte en lecture seule ; overlay chiffré en production. Restent à prévoir : TLS vers
Elasticsearch et S3 si le réseau n'est pas de confiance, comptes applicatifs dédiés MinIO/Elasticsearch, mot de
passe Redis, sauvegardes hors site.

**Vérifications faites** : rendu complet des piles par `docker stack config` (Docker 29.1, local et prod, avec et
sans logs/supervision) ; `docker compose config` du storage-mounter ; tests du dépôt (`tests/test_deploy_files.py`,
`tests/test_monitoring.py`, `tests/test_logs_stack.py`, `tests/test_secretfiles.py`) ; points d'entrée des images
Loki, Alloy et elasticsearch-exporter vérifiés. **Non vérifié** : un déploiement réel (convergence des
services, secrets montés, MinIO avec `MINIO_ROOT_*_FILE`, jobs FFmpeg créés par le lanceur sous Swarm, Traefik,
overlay multi-nœuds, reprise des volumes Compose). Premier essai recommandé sur un serveur de test :
`deploy local`, puis `verify`, un dépôt de vidéo (vignette, proxy), `docker service update --force mam_api`
(continuité), `backup`.

## 14. Docker Swarm ou Nomad ?

| Critère | Docker Swarm | HashiCorp Nomad |
|---|---|---|
| Installation | intégré à Docker (`swarm init`) | binaire + agents ; Consul (découverte) et Vault (secrets) recommandés |
| Format | Compose (déjà utilisé par le projet) | HCL (réécriture complète) |
| Secrets, configs, réseau overlay, maillage de routage | intégrés | via Vault, Consul / CNI |
| Jobs ponctuels, batch, planification par ressources | rudimentaire (`replicated-job`) | **point fort** (jobs batch paramétrés, files, préemption) |
| Volumes et pilotes de stockage | volumes locaux, plugins | CSI, host volumes |
| Écosystème, pérennité | stable, peu d'évolutions | actif ; licence BSL depuis 2023 |
| Compétences requises | Docker | Nomad + Consul (+ Vault) |

**Recommandation : Docker Swarm.** Theia tient sur un à trois nœuds, dont les services à fichiers sont de toute
façon liés au nœud média ; la limite de 8 transcodages est déjà appliquée par Redis et le lanceur, sans
ordonnanceur de batch. Swarm réutilise les fichiers Compose, les images et les compétences existantes et ajoute
ce qui manquait (secrets, configs immuables, mises à jour progressives avec retour arrière, placement, redémarrage)
pour une complexité opérationnelle minimale. Nomad deviendrait pertinent si le transcodage devait s'étaler sur
de nombreux nœuds hétérogènes avec planification fine par ressources (GPU, files prioritaires) : ce serait une
migration à part entière (HCL, Consul/Vault, échange des fichiers par S3), **non engagée sans validation**.
