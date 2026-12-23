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
| **Déploiement réel sur un Swarm à trois nœuds** (manager + 2 workers) | **testé sur un cluster de test** (3 nœuds Docker 29 « Docker-in-Docker » sur une même machine, pas sur le serveur de production) | `scripts/install.sh --worker root@W1 --worker root@W2 --no-build`, **logs et supervision compris**, de bout en bout : placement constaté (API, indexer, données sur le manager ; lanceur sur chaque worker ; transcoder + ingest sur le worker 1 ; transcoder-extra sur le worker 2), `verify` vert. **Transcodages parallèles** : 12 vidéos de 60 s déposées sur NFS → 36 jobs (vignette, proxy, pivot) tous `ready`, jusqu'à 4 conteneurs FFmpeg sur **chaque** worker en même temps, **8 au total au maximum**, aucun sur le manager, aucun conteneur restant à la fin. **SMB et NFS** (serveurs de test) ajoutés une fois par l'API : montés `rw` sur les 3 nœuds. **Ingest SRT** reçu sur l'IP du worker 1 (flux chiffré de 45 s) : enregistré, proxy en direct publié (23 segments) puis réutilisé comme proxy final sans réencodage, média indexé ; une source écrivant sur NFS dépose le fichier sur le partage et le scan suivant ne crée pas de doublon. **Logs** : Loki reçoit les 3 nœuds (étiquette `node`), y compris les conteneurs FFmpeg ; **supervision** : sources Grafana Prometheus, Loki et Jaeger OK (Alertmanager : service actif, mais Grafana répond « Plugin unavailable » à son test d’état), 10 tableaux de bord, toutes les cibles Prometheus `up`. Corrigé grâce à cet essai : métriques de `transcoder-extra` non collectées. Essai précédent à 2 nœuds : mot de passe Elasticsearch, tmpfs, dossier des montages, alias réseau des services de montage, scans arrêtés si PostgreSQL démarre après l'indexer. **Non testés** : deux machines physiques distinctes (pare-feu, latence), 3 ou 4 workers, coupure d'un worker pendant un transcodage |
| Configurations Prometheus / Loki / Alloy / Grafana | testées | `tests/test_monitoring.py`, `tests/test_logs_stack.py` ; tableaux de bord et alertes communs à Compose (déjà en production) |
| Lecture des secrets par fichier (`*_FILE`) | testée | `tests/test_secretfiles.py` |
| HTTPS (Traefik, `stack.prod.yml`) | rendu validé ; certificat auto-signé (création, renouvellement) testé hors Swarm (`tests/test_swarm_tls.py`) ; certificat réel non testé | dépend de votre DNS et de votre certificat |
| Plus de trois nœuds, registre d'images | **non testé** | procédure standard Docker, chapitre 4 ; le script accepte 4 workers |
| Annuaire AD/LDAP (secret `mam_secret_key`) | rendu validé ; synchronisation testée hors Swarm | OpenLDAP réel en LDAPS/StartTLS (`tests/test_ldap_real.py`, e2e) ; sous Swarm, seule la lecture du secret par fichier est testée |
| Ingest MXL (`stack.mxl.yml`) | rendu validé par Docker ; installation testée avec faux Docker (nœud unique et worker d'ingest, `tests/test_install_script.py`) ; catalogue publié par l'ingest et lu par l'api testé (`tests/test_mxl_catalog.py`) ; **réception d'un flux MXL réel sous Swarm non testée** | ingest MXL sur le nœud de l'ingest (premier worker ou nœud unique) ; voir chapitre 10 |

## 1. Architecture

```
                      ┌──── manager : « data » + « app » (mam.data, mam.app) ─────┐
   navigateur ──►     │ postgres  redis  minio  elasticsearch      volumes LOCAUX │
   (HTTP/HTTPS)       │ api  indexer  search-sync                                  │
        │             │ prometheus  grafana  alertmanager                          │
        ▼             │ storage-mounter PRINCIPAL (Compose, hors Swarm)            │
 accès direct (host)  └────────────────────────────────────────────────────────────┘
 (local : :8000 sur                     ▲ réseau overlay mam-backend (attachable)
  le nœud mam.app)    ┌──── worker 1 : « media » + « ingest » ──────────────────────┐
 ou Traefik (prod)    │ transcoder  ffmpeg-launcher  ingest      (socket Unix local)│   SRT 9000-9003/udp (host)
                      │ conteneurs FFmpeg dédiés (créés par le lanceur du nœud)     │
                      │ storage-mounter SECONDAIRE (Compose, hors Swarm)            │
                      └────────────────────────────────────────────────────────────┘
                      ┌──── worker 2…4 (facultatifs) : « media » ───────────────────┐
                      │ transcoder-extra  ffmpeg-launcher        (socket Unix local)│
                      │ conteneurs FFmpeg dédiés · storage-mounter SECONDAIRE       │
                      └────────────────────────────────────────────────────────────┘
   conteneurs FFmpeg : 12 au plus pour TOUT le cluster (Redis), et par nœud selon ses ressources
   tous les nœuds : cadvisor, node-exporter, alloy (mode global)
   placement libre : jaeger, exporters ; loki : nœud fixe (MAM_LOKI_NODE, défaut un manager)
```

Configurations prises en charge : **un seul serveur** portant les quatre étiquettes (`scripts/install.sh --swarm`),
ou **un manager** (`data`, `app`) **et 1 à 4 workers** (`media` ; le premier aussi `ingest`) (`scripts/install.sh
--swarm --worker A [--worker B…]`, chapitre « Manager et workers » ci-dessous). Pourquoi cette répartition : l'API et l'indexer sont
interactifs ou légers et interrogent PostgreSQL et Elasticsearch à chaque requête — sur le manager, ils n'entrent
jamais en concurrence de CPU avec les transcodages (l'interface reste fluide avec 12 conteneurs FFmpeg actifs) et
leurs échanges avec la base restent locaux ; les workers ne font que le travail lourd (FFmpeg) et la réception des
flux, et peuvent être saturés sans effet sur l'interface. Plusieurs workers : plus de transcodages en parallèle
(jusqu'à 12 dans le cluster, contre ce que permet un seul worker), sans stockage partagé ni passage par S3.

| Service | Image | Placement | Volumes | Exposition | Réplicas |
|---|---|---|---|---|---|
| postgres, redis, minio, elasticsearch | officielles, épinglées | `mam.data` | locaux | aucune | 1 |
| api | `mam-runtime` | `mam.app` | montages SMB/NFS (ro), tmpfs des métriques | local : `:8000` publié en mode host (nœuds `mam.app`) ; prod : Traefik | `API_REPLICAS` (local : au plus un par nœud `mam.app`, ramené automatiquement ; CPU réservé : `API_CPU_RESERVATION`, 0.25) |
| indexer | `mam-media` | `mam.app` | montages SMB/NFS (ro) | — | `INDEXER_REPLICAS` |
| transcoder | `mam-media` | `mam.ingest` | `mam-ffmpeg-work`, `launchersock`, montages (ro) | — | `TRANSCODER_REPLICAS` |
| transcoder-extra | `mam-media` | `mam.media` sans `mam.ingest` | idem ; jamais de proxy en direct (`TRANSCODER_LIVE=0`) | — | global (un par worker supplémentaire, aucun sinon) |
| db-backup | `mam-media` | `mam.data` | `/srv/DB_PGSQL` | — | 1 (copie locale de la base, un `pg_dump` par créneau) |
| guardian | `mam-runtime` | `mam.ingest` | `guardiandata`, stockages en lecture seule | — | 1 (guetteur, intégrité des médias) |
| ffmpeg-launcher | `mam-runtime` | `mam.media` | socket Docker, `launchersock` | — | global (un par nœud media) |
| ingest | `mam-media` | `mam.ingest` | `mam_ingestwork`, montages (rw) | 9000-9003/udp, mode host | 1 |
| search-sync | `mam-runtime` | `mam.app` | — | — | 1 |
| storage-mounter | `mam-mounter` | **chaque nœud app et media**, **Compose** | montages (rshared) | — | 1 par nœud |
| loki, alloy | grafana/loki 3.5.5, grafana/alloy v1.10.2 | `MAM_LOKI_NODE` / global | `lokidata`, `alloydata` | aucun (consultés dans Grafana) | 1 / global |
| prometheus, alertmanager, grafana | officielles | `mam.data` | locaux | Grafana : local `:3000` en mode host (nœud data) ; prod Traefik | 1 |
| jaeger, exporters | officielles | libre | — | aucune | 1 |
| cadvisor, node-exporter | officielles | global | lecture seule de l'hôte | aucune | global |
| traefik (prod) | `traefik:v3.8.3` | manager | socket (ro) | 80/443, mode host | 1 |

**Découverte de services** : DNS de Swarm sur l'overlay `mam-backend` (`postgres`, `minio`, `ffmpeg-launcher`…, VIP
par service) ; Prometheus découvre chaque réplica par `tasks.mam_<service>`. **Swarm ignore `build`, `depends_on`
et `container_name`** : les images sont construites à l'avance et les services réessaient seuls (politique de
redémarrage `any`) tant que leurs dépendances ne répondent pas.

**Fichiers de la pile** :

```
deploy/swarm/
  stack.yml                    commun : données (mam.data), API/indexer (mam.app), FFmpeg/ingest (mam.media), secrets, réseau
  stack.replica.yml            réplique de PostgreSQL sur un worker, prise de relais (dès qu'il y a un worker)
  stack.logs.yml               Loki (nœud fixe), Grafana Alloy (global)
  stack.monitoring.yml         Prometheus, Alertmanager, Grafana, Jaeger, cAdvisor et node-exporter (global), exporters
  stack.local*.yml             ports publiés directement (8000, 3000), sans TLS
  stack.prod*.yml              Traefik (80 → 443), overlay chiffré, hôtes MAM_HOST / GRAFANA_HOST
  stack.prod.ip.yml            accès par adresse IP (si MAM_HOST_IPS) : Grafana https://IP:3000, Traefik https://IP:8443
  stack.mxl.yml                ingest MXL (si MXL_DOMAIN) : image media-mxl, domaine du nœud de l'ingest sur /mxl ; api : catalogue
  node/storage-mounter.yml     montage SMB/NFS (Compose, un par nœud : CAP_SYS_ADMIN refusé aux services Swarm)
  mam.env.example, local.env, production.env.example
```

## 2. Stockage et affinité de nœud (à lire avant tout déploiement)

| Donnée | Où | Exigence |
|---|---|---|
| **Originaux, vignettes, proxys, pivots** | MinIO, volume `mam_miniodata` | nœud `mam.data` ; sauvegarde (chapitre 9). Pour la haute disponibilité : MinIO distribué ou S3 externe (`S3_ENDPOINT_URL`) — non fourni |
| Base (source de vérité) | PostgreSQL, `mam_pgdata` ; copie en continu dans `mam_pgreplica` (nœud `mam.replica`) | nœud `mam.data` ; réplique sur un worker et sauvegardes planifiées (chapitre 9) |
| Index de recherche | Elasticsearch, `mam_esdata` | reconstructible (`scripts/swarm.sh reindex`) |
| Files de tâches | Redis (AOF), `mam_redisdata` | perte tolérée (rattrapage depuis PostgreSQL) |
| Travail FFmpeg | `mam-ffmpeg-work` | **local au nœud media**, partagé par le transcoder et les conteneurs FFmpeg |
| Enregistrements d'ingest en cours | `mam_ingestwork` | **local au nœud media**, lu par les jobs de proxy en direct |
| Stockages SMB/NFS déclarés dans Theia | `MAM_STORAGE_ROOT` (`/srv/mam/storages`, créé sur chaque nœud par `scripts/swarm.sh deploy`) | montés **sur chaque nœud app et media** par le storage-mounter du nœud, à partir de la même configuration ; vus par api et indexer (manager), transcoder, conteneurs FFmpeg et ingest (worker) |

Conséquences :
- Les volumes Docker sont **locaux à un nœud** : chaque service à volume est épinglé par contrainte de placement.
  Si son nœud tombe, le service attend son retour (PostgreSQL : la réplique du worker peut prendre le relais, chapitre 9). **Aucun stockage partagé n'est
  requis** dans cette configuration ; un stockage partagé (NFS, Ceph…) ne serait utile que pour déplacer ces
  services librement, et n'est pas fourni.
- Sur chaque nœud media, le transcoder et le lanceur FFmpeg partagent le volume de travail **local** du nœud : le
  transcoder joint le lanceur de **sa** machine par un socket Unix posé dans le volume local `launchersock`
  (`LAUNCHER_URL=unix:///run/mam-launcher/launcher.sock`), jamais celui d'un autre nœud que le DNS du réseau overlay
  aurait pu lui donner. Les fichiers d'entrée viennent de S3 ou des montages SMB/NFS du nœud, les résultats repartent
  vers S3 : aucun fichier ne passe d'un nœud à l'autre.
- L'ingest SRT (ports publiés, enregistrements en cours dans `mam_ingestwork`) tourne sur **un** nœud (`mam.ingest`,
  le premier worker) ; seul le transcoder de ce nœud lit la file des proxys en direct (`derive-live`), les autres
  (`transcoder-extra`, `TRANSCODER_LIVE=0`) prennent vignettes, proxys, pivots et envois. API, indexer et
  search-sync n'ont pas de volume local : leurs réplicas peuvent augmenter librement sur le nœud app.
- Migration depuis Compose : les volumes ont **les mêmes noms** (`mam_pgdata`, `mam_miniodata`, `mam_esdata`,
  `mam_redisdata`, `mam-ffmpeg-work`, `mam_ingestwork`) ; déployée sur le même serveur, la pile Swarm reprend les
  données existantes (chapitre 6).

## 3. Jobs FFmpeg dans Swarm

- Chaque job (vignette, proxy H.264, pivot, proxy en direct) s'exécute dans un **conteneur dédié** créé par
  `ffmpeg-launcher` via le socket Docker de son nœud — **un worker** dès qu'il y en a, jamais le manager : image fixe (`MAM_IMAGE_MEDIA`), **sans réseau**, non root,
  système de fichiers en lecture seule, aucune capacité, limites `FFMPEG_CONTAINER_CPUS`, `FFMPEG_CONTAINER_MEMORY`
  et `FFMPEG_CONTAINER_PIDS`, seul le sous-dossier du job monté.
- **Supprimé à la fin** du job (succès, échec ou délai dépassé), au redémarrage du lanceur et par un nettoyeur
  périodique ; le statut et les logs du job restent dans PostgreSQL et Elasticsearch.
- **12 au maximum, toujours** : limite globale dans Redis (baux renouvelés), partagée par tous les workers, nœuds et
  réplicas ; `FFMPEG_MAX_CONTAINERS` peut la réduire, jamais la dépasser. Les jobs en trop attendent dans la file.
- **Limite par nœud** (plusieurs workers) : chaque transcoder connaît son nœud (`MAM_NODE={{.Node.Hostname}}`) ; une
  place n'est accordée que si le cluster (≤ 12) **et** le nœud (limite effective calculée par son lanceur : 80 % de sa
  mémoire, ses CPU) le permettent, dans le même script Redis. Un petit worker ne prend donc jamais plus que ce qu'il
  peut porter ; un worker arrêté rend ses places à l'expiration de ses baux (60 s).
- Pourquoi pas un service Swarm par job : la création d'un service par job (mode `replicated-job`) ajoute
  plusieurs secondes de planification, n'offre pas le nettoyage ni la remontée d'erreur directe, et imposerait
  d'échanger les fichiers par S3. Le lanceur existant, testé en production, est conservé : un par nœud media.
- Dimensionnement : `FFMPEG_MAX_CONTAINERS × FFMPEG_CONTAINER_CPUS/MEMORY` doit tenir sur le nœud media en plus
  du transcoder et de l'ingest (le lanceur borne aussi la limite effective à 80 % de la mémoire et 100 % des CPU
  du nœud). Avec `--worker`, `FFMPEG_CONTAINER_CPUS` (auto) est calculé sur le plus petit worker et sur sa part
  des places (2 workers, limite 12 : 6 places chacun) ; plusieurs workers : `FFMPEG_MAX_CONTAINERS=12` par défaut.

## 4. Prérequis et initialisation du cluster

- Docker Engine ≥ 25 sur chaque nœud (testé : 29.1) ; `openssl`, `git`, `curl` sur le nœud manager.
- Entre nœuds (pare-feu, réseau privé) : **2377/tcp** (gestion), **7946/tcp+udp** (découverte), **4789/udp**
  (overlay VXLAN) ; en production, overlay chiffré (IPsec, protocole ESP). Ne jamais exposer 2377 sur Internet.
- Modules noyau `cifs` et `nfs` sur chaque nœud (stockages SMB/NFS montés sur le manager et sur chaque worker).
- Ressources minimales, un nœud tout-en-un avec logs et supervision : 4 CPU, 8 Go de RAM, 30 Go de disque.

```bash
docker swarm init --advertise-addr <IP_PRIVÉE_DU_MANAGER>      # premier nœud (manager)
scripts/swarm.sh label <NŒUD> data app media ingest             # un nœud tout-en-un
# workers : scripts/install.sh --swarm --worker A [--worker B] fait tout (chapitre « Manager et workers ») ; à la main :
#   scripts/swarm.sh join USER@A ; scripts/swarm.sh label <A> ingest ; scripts/swarm.sh join USER@B
#   scripts/swarm.sh label <MANAGER> data app
docker node ls && scripts/swarm.sh status                       # nœuds et étiquettes
stat -c %g /var/run/docker.sock                                 # → DOCKER_GID dans deploy/swarm/<env>.env
```

Images : construites sur le manager (`scripts/swarm.sh build`) ; avec des workers, **copiées par SSH** sur chacun à chaque
`build` et `deploy` (`docker save | ssh docker load`, seulement si elles diffèrent), sans registre. Un **registre**
(`MAM_REGISTRY`, `build` pousse les images) reste possible et remplace la copie.

### Manager et workers

Ordre à suivre, de la préparation des workers au déploiement. Exemple : manager `192.168.1.73`, worker
`192.168.1.173`, utilisateur `mam` (le nom d'utilisateur est sensible à la casse). Les étapes 1 à 3 se font une
fois par worker ; l'étape 4 (`install.sh`) enchaîne ensuite tout le reste depuis le manager.

```bash
ssh-copy-id mam@192.168.1.173                                   # 1. SSH par clé vers chaque worker
ssh mam@192.168.1.173 nvidia-smi                                # 2. carte NVIDIA : pilote fonctionnel
sudo scripts/firewall.sh                                           # 3. pare-feu, sur chaque nœud (si ufw)
sudo -E scripts/install.sh --swarm --worker mam@192.168.1.173   # 4. cluster (join), GPU, déploiement
scripts/swarm.sh verify                                            # 5. vérification
```

Deux workers FFmpeg : `--worker mam@192.168.1.173 --worker mam@192.168.1.174` (le premier reçoit l'ingest SRT).

#### 1. SSH

Le script, lancé sur le manager, se connecte à chaque worker par SSH, **par clé et sans mot de passe**.

```bash
# sur chaque worker : serveur SSH actif (sshd sur Arch/CachyOS/Fedora, ssh sur Debian/Ubuntu)
sudo systemctl enable --now sshd
# sur chaque worker dont ufw est actif : SSH autorisé depuis le manager seulement
sudo ufw allow from 192.168.1.73 to any port 22 proto tcp
# sur le manager : clé SSH (sans phrase de passe, ou chargée dans ssh-agent), puis copie sur chaque worker
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519      # « No identities found » : cette étape manque
ssh-copy-id mam@192.168.1.173                       # demande une fois le mot de passe du worker
ssh -o BatchMode=yes mam@192.168.1.173 hostname     # doit répondre sans demander de mot de passe
```

| Symptôme | Cause | Correction |
|---|---|---|
| `ssh-copy-id: ERROR: No identities found` | aucune clé sur le manager | `ssh-keygen` (ci-dessus) |
| `Connection refused` sur le port 22 | serveur SSH arrêté sur la cible | `sudo systemctl enable --now sshd` |
| `ssh` ou `ssh-copy-id` attend sans fin | pare-feu de la cible qui ignore les paquets (ufw par défaut) | règle `ufw allow` ci-dessus |


#### 2. Pilote NVIDIA et `nvidia-smi` (worker avec carte graphique)

Les conteneurs FFmpeg tournent sur les workers : c'est **sur eux** que le GPU sert (encodage NVENC des proxys,
contrôle PAD en OpenCL), jamais sur le manager. Worker sans carte NVIDIA : passer à l'étape 3 (transcodage CPU).

Le **pilote** n'est jamais installé par le script : l'installer sur le worker, redémarrer, puis vérifier.

```bash
lspci | grep -i nvidia              # la carte est vue par le système
sudo ubuntu-drivers install         # Ubuntu ; Debian : nvidia-driver ; Fedora : akmod-nvidia (RPM Fusion) ; Arch : nvidia
sudo reboot
nvidia-smi                          # doit lister la carte et la version du pilote (sinon : transcodage CPU)
```

Le **toolkit** (`nvidia-container-toolkit`, runtime `nvidia` de Docker) est ensuite installé par `install.sh` à
l'étape « GPU des workers » : détection par SSH, **confirmation**, puis installation (dépôt officiel NVIDIA ;
Arch : paquet de la distribution), `nvidia-ctk runtime configure --runtime=docker` et **redémarrage de Docker sur
le worker** (lanceur FFmpeg, ingest et montage du worker redémarrent). Si `sudo` demande un mot de passe sur le
worker, il est saisi dans une session SSH interactive : lancer `install.sh` depuis un terminal. Sans terminal, ou
en cas de refus, le worker reste en CPU et la marche à suivre est affichée dans « À faire ». À la main
(Debian/Ubuntu) :

```bash
K=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o $K
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed "s#deb https://#deb [signed-by=$K] https://#g" | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt-get update && sudo apt-get install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker
docker info --format '{{json .Runtimes}}' | grep -o nvidia   # runtime présent
```

#### 3. Pare-feu (ufw)

Avant l'adhésion au cluster : le worker doit joindre `IP_MANAGER:2377`. Le plus simple : `scripts/firewall.sh` sur **chaque** nœud. Il demande l'IP du manager,
celles des workers (le premier reçoit l'ingest SRT) et le sous-réseau des utilisateurs, déduit le rôle du nœud de ses
adresses, affiche les règles puis attend « oui » avant de les ajouter (`--dry-run` : affichage seul ; options
`--manager IP --worker IP… --lan CIDR --node IP --yes` pour un usage sans questions). Il n'active pas ufw et ne retire
aucune règle. À la main (sur **chaque** nœud, en remplaçant `PAIR` par l'IP de l'autre nœud, ou en
répétant pour chaque autre nœud). Les ports du Swarm ne sont ouverts qu'aux autres nœuds, jamais à tout le réseau :

```bash
PAIR=192.168.1.173                                       # sur le manager ; sur le worker : PAIR=192.168.1.73
sudo ufw allow from $PAIR to any port 22   proto tcp     # SSH (utile surtout sur les workers)
sudo ufw allow from $PAIR to any port 2377 proto tcp     # gestion du cluster
sudo ufw allow from $PAIR to any port 7946 proto tcp     # découverte des nœuds
sudo ufw allow from $PAIR to any port 7946 proto udp
sudo ufw allow from $PAIR to any port 4789 proto udp     # réseau overlay (VXLAN)
# accès des utilisateurs, limité au réseau local (adapter le sous-réseau)
sudo ufw allow from 192.168.1.0/24 to any port 8000 proto tcp        # interface et API (MAM_HTTP_PORT)
sudo ufw allow from 192.168.1.0/24 to any port 3000 proto tcp        # Grafana (GRAFANA_PORT)
sudo ufw allow from 192.168.1.0/24 to any port 9000:9003 proto udp   # SRT, sur le nœud d'ingest seulement
sudo ufw status numbered                                 # vérification
```

Retour arrière : `sudo ufw status numbered` puis `sudo ufw delete <NUMÉRO>` (ou `sudo ufw delete allow from …`
avec la même règle). Les ports publiés par Docker (8000, 3000, 9000-9003) passent par les règles iptables de Docker
et peuvent rester joignables même sans règle ufw : ces règles documentent l'intention et servent si Docker ne gère
pas iptables. Ne jamais ouvrir 2377, 7946 ni 4789 sur Internet.

#### 4. Cluster : `install.sh` et jeton d'adhésion

`sudo -E scripts/install.sh --swarm --worker mam@192.168.1.173`, sur le manager. Le script crée le cluster
(`docker swarm init`, après accord) s'il n'existe pas, fait rejoindre chaque worker avec le **jeton d'adhésion**
(passé par l'entrée standard de ssh, puis renouvelé), traite le GPU de chaque worker (étape 2), puis étiquettes,
images, secrets, déploiement et montages (tableau ci-dessous).

| Symptôme | Cause | Correction |
|---|---|---|
| `A valid join token is necessary to join this cluster` | jeton d'adhésion non transmis au worker | rejoindre le cluster à la main (ci-dessous) |
| le script s'arrête : 2377 injoignable | pare-feu | étape 3 |

**Rejoindre le cluster à la main** (si `install.sh` échoue à l'étape « docker swarm join ») :

```bash
docker swarm join-token worker                         # sur le manager : affiche la commande d'adhésion
docker swarm join --token SWMTKN-1-… 192.168.1.73:2377 # sur le worker : coller la commande affichée
docker node ls                                         # sur le manager : le worker doit être « Ready »
sudo -E scripts/install.sh --swarm --worker mam@192.168.1.173   # sur le manager : reprend la suite
```

`install.sh` voit que le worker est déjà membre de ce cluster, saute l'adhésion et poursuit (étiquettes, images,
montages, déploiement). Le jeton donne accès au cluster : ne pas le conserver ni le publier ; après l'adhésion,
le renouveler sur le manager (`docker swarm join-token --rotate worker`). Diagnostic, sur le manager :

```bash
git log --oneline -1                                   # version à jour du dépôt
docker swarm join-token -q worker | sudo -u mam -H -- ssh mam@192.168.1.173 \
  "sh -c 'read -r t; echo recu=\$(echo \$t | cut -c1-12)'"   # « recu=SWMTKN-1-… » attendu ; « recu= » : jeton perdu
```

#### 5. Vérification

```bash
docker node ls                      # manager et workers « Ready »
scripts/swarm.sh status             # étiquettes : manager data app ; workers media (le premier : ingest)
scripts/swarm.sh verify             # réplicas, /ready, montage de chaque worker, conteneurs FFmpeg ≤ 12
```

En fin d'installation, `install.sh` affiche pour chaque worker le résultat d'un **encodage d'essai `h264_nvenc`** et
d'une **analyse OpenCL d'essai** dans un vrai conteneur de job (« transcodage GPU vérifié » ou la raison du mode
CPU), l'adresse de la page de création du premier administrateur et son **code d'installation**
(`scripts/swarm.sh setup-code` pour le réafficher).

#### Ce que fait `install.sh --swarm --worker`

| Étape | Ce que fait le script |
|---|---|
| Prérequis | SSH par clé vers chaque worker (`BatchMode` : jamais de mot de passe demandé ; sous `sudo`, ssh tourne avec le compte appelant `SUDO_USER` et sa clé `~/.ssh`, pas celle de root ; commandes distantes exécutées par `sh`, quel que soit le shell de connexion du compte : bash, zsh, fish), Docker et `docker compose` utilisables par cet utilisateur sur chaque worker, même architecture CPU que le manager ; 4 workers au plus |
| Cluster | `docker swarm init` sur ce serveur s'il n'est dans aucun cluster (**après accord**, ou `--yes`) ; vérifie que chaque worker joint `IP_MANAGER:2377` ; le fait rejoindre (`docker swarm join`, jeton passé par l'entrée standard de ssh, puis **renouvelé** : `join-token --rotate`) ; refuse un worker membre d'un autre cluster |
| Placement | manager : `mam.data`, `mam.app` ; chaque worker : `mam.media` ; **le premier** aussi `mam.ingest`. Si le manager portait `mam.media`/`mam.ingest` (installation à un nœud existante), confirmation avant d'y retirer FFmpeg et l'ingest : un enregistrement SRT en cours serait interrompu, les jobs FFmpeg en cours sont repris par la file. Installation antérieure sans `mam.ingest` : ajoutée seule à l'unique nœud media (placement inchangé) |
| Capacité | `FFMPEG_MAX_CONTAINERS` : limite du **cluster** (12 par défaut avec plusieurs workers, 4 sinon, `--ffmpeg-max`) ; `FFMPEG_CONTAINER_CPUS` (auto) : CPU du plus petit worker ÷ sa part des places ; `MAM_WORKERS` mémorisé dans `deploy/swarm/local.override.env` |
| GPU | sur chaque worker : carte et pilote (`nvidia-smi`) détectés par SSH ; toolkit et runtime NVIDIA installés après accord, Docker du worker redémarré ; manager ignoré (FFmpeg n'y tourne pas) ; `--no-gpu` : rien |
| Images | `build` sur le manager, copie sur chaque worker (3 images) |
| Montages | dossier `MAM_STORAGE_ROOT` créé sur chaque nœud avant le déploiement (Swarm refuse un service dont la source d'un montage n'existe pas) ; storage-mounter **principal** sur le manager et **secondaire** sur chaque worker, démarrés ou mis à l'image du déploiement par `scripts/swarm.sh deploy` (hors de la pile : Compose sur chaque nœud ; à la main : `mounter`, `worker-mounter`, rôle d'après ses étiquettes : `media` ou `media,ingest`) : fichier Compose et secrets copiés dans `~/.mam-node/` du worker (dossier 0700, fichiers 0600, contenu par l'entrée standard de ssh) |
| SRT | ports publiés sur le premier worker ; `INGEST_PUBLIC_HOST` de `mam.env` = son adresse (sauf valeur déjà renseignée ou `--public-host`) |
| Vérification | `scripts/swarm.sh verify` : réplicas (services globaux compris), `/ready`, conteneurs FFmpeg ≤ 12 **sur l'ensemble des nœuds**, service de montage de chaque worker sain |

**Pare-feu** (jamais modifié par le script) : entre tous les nœuds, **2377/tcp, 7946/tcp+udp, 4789/udp** ; le
script s'arrête avec ce message si 2377 n'est pas joignable. Accès des utilisateurs : `http://IP_DU_MANAGER:8000`
(nœud `mam.app` : port publié en mode host, l'API voit l'adresse réelle du client) ; SRT : `srt://IP_DU_PREMIER_WORKER:9000…9003`.
Sortie réseau : les briques de workflow **Livrer** et **Archiver** et les **sauvegardes de la base** se connectent depuis les **workers** (service
transcoder) aux destinations de Paramètres → Destinations (SFTP 22, FTP / FTPS 21 et ports passifs, S3 443) ; le
déclencheur **Webhook** est appelé de l'extérieur sur l'adresse publique de l'API (`MAM_PUBLIC_URL`, HTTPS par Traefik
en production). En Compose (serveur unique), même fonctionnement : tout part du même hôte.

**Stockages SMB/NFS** : ajoutés une seule fois dans le menu Stockage, montés automatiquement sur tous les nœuds
([ingest.md](ingest.md), « Plusieurs nœuds ») ; la carte du stockage affiche l'état de chaque nœud. Le NAS doit
accepter **toutes** les adresses (export NFS, pare-feu du NAS). Un worker sans accès affiche l'erreur et ne peut
pas transcoder ces médias (un autre worker les prend s'il y accède) ; un ingest n'exige l'écriture que sur le
nœud de l'ingest.

**Ajouter un worker** : relancer `scripts/install.sh --swarm` avec la liste complète (`--worker A --worker B`) ;
`deploy` crée le lanceur et le `transcoder-extra` du nouveau nœud, sans toucher aux autres. Une pile antérieure
(lanceur en un seul exemplaire) est convertie au premier `deploy` : l'ancien lanceur est retiré juste avant
(Swarm ne change pas le mode d'un service), les jobs en cours sont repris par la file.

**Limites** : 4 workers au plus, un seul nœud d'ingest ; pas de haute disponibilité, base exceptée (nœud arrêté : la partie qu'il
porte s'arrête ; PostgreSQL a une réplique sur un worker, chapitre 9 ; un worker FFmpeg arrêté rend ses places en 60 s et les autres continuent ; l'arrêt du nœud
d'ingest arrête l'ingest SRT et les proxys en direct). Retirer un worker supplémentaire :
`scripts/swarm.sh unlabel <WORKER> media`, puis sur lui `docker compose -f ~/.mam-node/storage-mounter.yml down &&
docker swarm leave`, `docker node rm <WORKER>`, et le retirer de `MAM_WORKERS` dans `local.override.env`. Retirer
tous les workers : `scripts/swarm.sh label <MANAGER> media ingest`, `scripts/swarm.sh deploy local`, puis les
étapes précédentes pour chacun.

## 5. Premier déploiement

**Le plus simple** : sur un nœud manager, `scripts/install.sh --swarm` (options `--replicas N`,
`--worker-replicas N`, `--profile station`, `--api-port`…) enchaîne les étapes ci-dessous pour un déploiement
`local` (sans TLS) : **administrateur Grafana en premier** (nom et mot de passe demandés à la première installation ;
ensuite, proposition de les changer, ou `--reset-grafana-credentials` [`--grafana-user NOM`
`--grafana-password-file FICHIER`] : appliqués après le déploiement par `grafana cli` et l'API de Grafana ; mot de passe
dans `secrets/grafana_admin_password`, lisible avec `sudo cat`), étiquettes (nœud unique), `mam.env` (réglages de l'application : proposés au lancement, ou
`--set CLÉ=VALEUR`, `--audit-retention`… ; aussi lus pour les fichiers de pile, ex. rétention de Loki), réglages du
cluster dans `deploy/swarm/local.override.env`,
`build`, `secrets` (repris du `.env` d'une installation Compose existante), `deploy local`, `mounter`, `setup`,
`verify` ; avec `--worker USER@HÔTE`, en plus : cluster, rattachement du worker, copie des images, montage sur le
worker (« Manager et workers » ci-dessus). Le script le propose aussi de lui-même quand il détecte un cluster Swarm.

**Mode local ou production : première question du script.** Lancé dans un terminal (sans `--yes`), `scripts/install.sh`
demande d'abord le mode : **1) local**, HTTP direct (`http://IP:8000`, Grafana `http://IP:3000` ; Compose ou Swarm) ;
**2) production**, HTTPS par Traefik (Docker Swarm). En production, il demande ensuite le **nom DNS** de Theia (ex.
`theia.av` ; Grafana : `grafana.<nom>`) puis s'il faut **garder l'accès par adresse IP** (oui par défaut : `https://IP`
pour Theia, `https://IP:3000` pour Grafana, adresse ajoutée au certificat). Défauts : choix de l'exécution précédente.
Sans cluster ni `--worker`, la production propose de créer un Swarm à un nœud sur ce serveur. Équivalents sans question
(`--yes`, automatisation) : `--https NOM`, `--https-ip IP[,IP]|auto|off` (défaut `auto` : adresse du manager dans le
cluster), `--no-https`.

**Tableau de bord de Traefik** (production) : `https://traefik.<MAM_HOST>` (`TRAEFIK_HOST` pour un autre nom), et
`https://IP:8443` avec l'accès par adresse IP ; lien dans Paramètres → Outils (consultée par adresse IP, l'interface
garde l'IP pour Grafana et Traefik). Lecture seule (routes, services, certificats), jamais en mode « insecure »,
derrière un mot de passe : utilisateur et mot de passe demandés par `scripts/install.sh` en production, comme pour
Grafana (`--traefik-user`, `--traefik-password-file`, `--reset-traefik-credentials` ; sinon `admin` et mot de passe
aléatoire), mot de passe dans `secrets/traefik_dashboard_password` (0600 ; secret Swarm `mam_traefik_users` :
empreinte seulement ; nom mémorisé dans `prod.override.env`). Changer : `scripts/swarm.sh dashboard-password
[--user NOM] [--password-file FICHIER]` (sans fichier : aléatoire), puis `deploy prod`. Supervision : tableau de bord
Grafana « Theia — Traefik » (métriques de Traefik lues par Prometheus sur le réseau interne, jamais publiées).

**Durée du certificat auto-signé** : 10 ans (`MAM_TLS_DAYS`, 3650 jours par défaut), jamais au-delà de l'autorité
locale (créée pour 20 ans ; recréée quand il lui reste moins d'un an, à réimporter alors sur les postes). Appareils
Apple (Safari, macOS, iOS) : 825 jours au plus, sinon refusé : `MAM_TLS_DAYS=825` dans `production.env`, puis
`scripts/swarm.sh tls --self-signed` et `deploy prod`. Certificat expiré : mêmes deux commandes.

**Production (HTTPS par Traefik) en une commande** : `scripts/install.sh --https theia.av [--worker USER@HÔTE] --yes`.
En plus de ce qui précède : `deploy/swarm/production.env` créé ou mis à jour (`MAM_HOST`, `MAM_HOST_IPS`,
`GRAFANA_HOST` = `grafana.<nom>` sauf `--grafana-host`, `GRAFANA_PUBLIC_URL`), ports 80/443 (et 3000 avec l'accès par
IP) du manager contrôlés, pile `deploy prod`, vérification en HTTPS par le nom et par chaque adresse IP (redirection
HTTP comprise). Certificat : `--tls-cert fullchain.pem --tls-key privkey.pem`, sinon
**certificat auto-signé** par une autorité locale (`secrets/tls/ca.pem`, à importer dans les navigateurs des postes),
créé au premier `deploy prod` et **renouvelé automatiquement** à chaque `deploy prod` s'il expire sous 30 jours ou ne
couvre plus `MAM_HOST` / `GRAFANA_HOST` / `MAM_HOST_IPS` (nouveau secret horodaté retenu dans `prod.override.env`,
ancien retiré). Un
certificat fourni n'est jamais remplacé : avertissement seulement. Choix mémorisé (`MAM_INSTALL_DEPLOY=prod`) ;
`--no-https` revient au HTTP direct. Restent à faire : DNS (ou `/etc/hosts` des postes) vers le manager, pare-feu
(`scripts/firewall.sh` ouvre alors 80/443 sur le manager au lieu de 8000/3000, et 3000/8443 avec l'accès par IP ; sous
firewalld : `firewall-cmd --permanent --add-service=http --add-service=https [--add-port=3000/tcp --add-port=8443/tcp]`). Réglages du cluster
(`local.override.env`) communs aux deux environnements ; `deploy prod` contrôle aussi un réseau `mam-backend` créé
par un déploiement local (sous-réseau réel retenu pour `X-Forwarded-For`, avertissement s'il n'est pas chiffré).

Étapes manuelles équivalentes :

```bash
cp deploy/swarm/mam.env.example deploy/swarm/mam.env           # réglages non secrets de l'application
cp deploy/swarm/production.env.example deploy/swarm/production.env   # prod : hôtes, réplicas, ressources
scripts/swarm.sh build                                          # images mam-runtime / mam-media / mam-mounter:<commit>
sudo -E scripts/swarm.sh secrets                                # secrets aléatoires (et /etc/mam/secrets pour storage-mounter ;
                                                                # fichiers manquants recopiés des secrets Swarm si la pile tourne)
scripts/swarm.sh join mam@192.168.1.83                          # avec workers seulement : chacun (puis label manager data app)
scripts/swarm.sh tls fullchain.pem privkey.pem                  # prod seulement : certificat HTTPS (facultatif :
                                                                # sans lui, deploy prod crée un certificat auto-signé)
scripts/swarm.sh deploy local                                   # ou : deploy prod   (options --no-logs, --no-monitoring)
# montage SMB/NFS : démarré par deploy (principal sur le manager, secondaire sur chaque worker) et contrôlé par
# verify ; à la main seulement après un changement de secrets : sudo -E scripts/swarm.sh mounter / worker-mounter USER@HÔTE
scripts/swarm.sh setup                                          # compte de supervision Elasticsearch, rôle PostgreSQL
                                                                # pg_monitor ; retire les anciens comptes Kibana/Filebeat
scripts/swarm.sh verify http://<IP_DU_NŒUD>:8000                # réplicas, /ready, conteneurs FFmpeg ≤ 12
```

Puis ouvrir `http://<IP_DU_NŒUD>:8000/` (local) ou `https://MAM_HOST/` (prod) et **créer immédiatement le premier
administrateur** (page de configuration initiale, ouverte tant qu'aucun administrateur n'existe). Accès :

| | Local (`stack.local*.yml`) | Production (`stack.prod*.yml`) |
|---|---|---|
| Theia | `http://IP:8000` (nœud(s) `mam.app` ; mode host) | `https://MAM_HOST` ; aussi `https://IP_MANAGER` si accès par IP (`MAM_HOST_IPS`) |
| Grafana (compte `GRAFANA_ADMIN_USER`, défaut `admin` ; secret `mam_grafana_admin_password`) | `http://IP_DU_NŒUD_DATA:3000` (mode host : port ouvert sur ce nœud seulement) | `https://GRAFANA_HOST` ; aussi `https://IP_MANAGER:3000` si accès par IP |
| Logs (Grafana, tableau de bord « Theia — Logs ») | `http://IP_DU_NŒUD_DATA:3000/d/mam-logs` | `https://GRAFANA_HOST/d/mam-logs` |
| Tableau de bord Traefik (`admin`, `secrets/traefik_dashboard_password`) | — | `https://traefik.MAM_HOST` ; aussi `https://IP_MANAGER:8443` si accès par IP |
| Ingest SRT | `srt://IP_NŒUD_INGEST:9000…9003` (UDP, mode host ; le premier worker) | idem |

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

Ingest MXL : `scripts/install.sh --swarm` reprend le choix MXL du `.env` Compose (`MAM_INSTALL_MXL` ; domaine par
défaut `/dev/shm/mxl`) ; avec `--worker`, l'ingest MXL passe sur le premier worker, où doivent alors tourner les
applications MXL. Les sources MXL enregistrées en base restent utilisables (chapitre 10).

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
  la nouvelle tâche n'est pas saine pendant 30 s (`failure_action: rollback`). Exception : l'api en **local**
  (`stack.local.yml`, port en mode host) passe en `stop-first`, le nouveau conteneur ne pouvant pas prendre le port
  tenu par l'ancien ; avec un seul nœud `mam.app`, une mise à jour coupe l'API quelques secondes.
- Services à volume (bases, lanceur, ingest) : `order: stop-first` (jamais deux écrivains sur un volume local).
- Arrêt propre : `stop_grace_period` (transcoder 120 s, ingest 120 s, indexer 90 s) ; une tâche interrompue est
  reprise par la file (`TASK_VISIBILITY_TIMEOUT`) et le rattrapage depuis PostgreSQL.
- Configurations (Prometheus, Loki, Alloy, Grafana, alertes) : configs Swarm immuables, renommées à chaque changement
  de contenu (`MAM_CONFIG_VERSION`, empreinte calculée par le script) : un `deploy` suffit.
- Une migration irréversible (suppression de colonne…) se prépare avec un dump préalable (chapitre 9).

### PostgreSQL 16 → 18 et Redis 7.4 → Valkey 9

Les versions qui passent à PostgreSQL 18 et Valkey demandent une migration des volumes, une seule fois. Les fichiers
de PostgreSQL ne passent pas d'une version majeure à l'autre, et Valkey ne lit pas les données de Redis 7.4.
`scripts/swarm.sh deploy` refuse de déployer tant que la migration n'est pas faite (contrôle
`scripts/upgrade-datastores.sh --check` sur le nœud data).

```bash
scripts/swarm.sh backup                  # 1. dump de la base, pile encore en marche
scripts/swarm.sh rm                      # 2. arrêt de la pile (volumes et secrets conservés)
scripts/upgrade-datastores.sh            # 3. migration, sur le nœud data
git pull && scripts/swarm.sh build && scripts/swarm.sh deploy prod   # 4. nouvelle version
```

L'étape 3 fait un dump complet (rôles et mots de passe compris) dans `~/mam-backups`, garde une copie de chaque
ancien volume (`mam_pgdata_pre_upgrade`, `mam_redisdata_pre_upgrade`), restaure la base dans PostgreSQL 18 et vérifie
le nombre de lignes de chaque table et les rôles. Les files Valkey repartent vides : le rattrapage depuis PostgreSQL
remet en file le travail en attente. Retour arrière : `scripts/swarm.sh rm`,
`scripts/upgrade-datastores.sh --rollback`, puis redéployer le commit précédent. Après quelques jours sans
incident : `docker volume rm mam_pgdata_pre_upgrade mam_redisdata_pre_upgrade`.

## 8. Secrets : création et rotation

| Secret Swarm | Utilisé par |
|---|---|
| `mam_postgres_password`, `mam_database_url` | PostgreSQL ; application, storage-mounter, jobs |
| `mam_s3_access_key`, `mam_s3_secret_key` | MinIO ; application |
| `mam_es_password` | Elasticsearch (`elastic`) ; application, setup |
| `mam_launcher_token`, `mam_mounter_token` | transcoder ↔ lanceur ; API ↔ storage-mounter |
| fichier `mounter_peer_token` (pas un secret Swarm) | storage-mounter du manager ↔ celui du worker : identifiants SMB transmis chiffrés. Créé par `scripts/swarm.sh mounter` dans `/etc/mam/secrets`, copié dans `~/.mam-node/secrets` du worker ; ni l'API ni les autres services ne le reçoivent. Rotation : le remplacer sur le manager, puis `mounter` et `worker-mounter` |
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

**Secrets supprimés puis recréés, volumes conservés** : `scripts/swarm.sh secrets` génère de **nouvelles** valeurs,
que PostgreSQL ne connaît pas (son mot de passe est celui de la création de `mam_pgdata`). Les recréer avec
`--from-env` à partir de l'ancien `.env`, ou aligner la base : `scripts/pg-password.sh` (nœud data), puis
`scripts/swarm.sh setup` pour les comptes de supervision.

Pour un mot de passe de base (PostgreSQL, Elasticsearch, MinIO), changer **d'abord** le mot de passe dans le
service (`ALTER ROLE mam PASSWORD …`, API de sécurité Elasticsearch, `mc admin`), puis faire tourner le secret
(et `mam_database_url`, et `/etc/mam/secrets/database_url` du manager, puis `scripts/swarm.sh worker-mounter` pour
le recopier sur le worker). Certificat TLS : `scripts/swarm.sh tls cert key` (nouveau secret horodaté, nom retenu
dans `deploy/swarm/prod.override.env`), puis `deploy prod` ; auto-signé : renouvelé par `deploy prod`, ou à la demande
`scripts/swarm.sh tls --self-signed`.

`mam_secret_key` : après une rotation (`MAM_SECRET_SECRET_KEY=mam_secret_key_v2`, `deploy`), le mot de passe du
compte de service AD/LDAP chiffré avec l'ancienne clé devient illisible ; l'écran Annuaire AD/LDAP le signale :
le ressaisir. Une migration depuis Compose (`scripts/swarm.sh secrets --from-env .env`) reprend `MAM_SECRET_KEY`
du `.env` : le mot de passe enregistré reste lisible.

## 9. Réplique, sauvegarde et restauration

### Réplique de PostgreSQL

Dès qu'il y a un worker, `scripts/swarm.sh deploy` place une seconde base sur lui (`postgres-replica`, étiquette
`mam.replica`, sur le worker de l'ingest) : elle recopie en continu la base du manager (réplication asynchrone).
`POSTGRES_REPLICA=off` dans `deploy/swarm/mam.env` s'en passe.

| Panne | Ce qui se passe |
|---|---|
| PostgreSQL du manager ne démarre plus (données abîmées, disque plein) ou ne répond plus | redémarrage tenté, puis la réplique devient **seule** la base principale. L'application s'y reconnecte d'elle-même |
| L'ancienne base revient | elle repart en réplique ; ses anciennes données restent dans `18/docker.ancienne` du volume `mam_pgdata` jusqu'à la bascule suivante |
| Machine du manager éteinte, en veille ou coupée du réseau | **pas de prise de relais automatique** : vue du worker, une machine en veille ressemble à une machine morte, et deux bases principales donneraient des données divergentes. `scripts/swarm.sh db-promote`, une fois sûr qu'elle est arrêtée |
| Réplique ou worker en panne | la base principale continue ; au retour, la réplique rattrape son retard ou se recopie entièrement |

La réplication étant asynchrone, les toutes dernières écritures avant une panne peuvent manquer ; une réplique qui n'était
plus à jour depuis `HA_SYNC_MAX_AGE` (120 s) n'est pas promue d'office. **La réplique ne remplace pas une sauvegarde** : une
suppression par erreur y est recopiée aussitôt.

```bash
scripts/swarm.sh db-status       # base principale, réplique, retard (aussi dans Paramètres → Sauvegardes de la base)
scripts/swarm.sh db-switchover   # échange les rôles proprement (retour sur le manager après une panne, maintenance)
scripts/swarm.sh db-promote      # machine de la base principale perdue : la réplique prend sa place
```

**Promouvoir la réplique à la main**, seulement si la **machine** de la base principale est perdue (une panne de PostgreSQL seul
est rattrapée automatiquement) :

1. Vérifier que cette machine est vraiment éteinte, pas seulement en veille ou débranchée du réseau. En cas de doute,
   l'éteindre : deux bases principales donneraient des données différentes.
2. Un manager Swarm fonctionne encore : y lancer `scripts/swarm.sh db-promote`. Sinon (un seul manager, et c'est lui qui est
   perdu), sur le worker qui porte la réplique :

   ```bash
   docker exec $(docker ps -q -f name=mam_postgres-replica) bash /etc/theia/ha.sh status    # attendu : réplique …
   docker exec $(docker ps -q -f name=mam_postgres-replica) bash /etc/theia/ha.sh promote   # attendu : promue
   ```

   La commande refuse si la base principale répond encore.
3. Au retour de l'ancienne machine, sa base se remet seule en réplique. `scripts/swarm.sh db-status` pour vérifier, puis
   `scripts/swarm.sh db-switchover` pour revenir dessus.

⚠ Avec un seul manager, promouvoir sauve la base mais ne relance pas Theia : l'API, MinIO et Redis étaient sur la machine perdue.
Si elle peut redémarrer vite, mieux vaut attendre ; rien n'est à promouvoir. Les toutes dernières écritures non recopiées sont perdues.

L'application reçoit les deux adresses (`DB_REPLICA_HOST`) et garde celle qui accepte les écritures. Alertes : réplique
déconnectée, réplique en retard, base basculée sur le worker. Fonctionnement : `deploy/postgres/ha.sh`.

### Quand un service s'arrête

Docker relance un service arrêté, et ce qui était en cours reprend sans intervention. Un travail interrompu est refait depuis le
début, sans doublon.

| Service perdu | Pendant la panne | Au retour |
|---|---|---|
| Redis | dépôts acceptés ; traitements en attente | reprise en quelques secondes ; média déposé pendant la panne : 3 à 4 min |
| MinIO | dépôts et lecture refusés ; traitements en attente. MinIO figé : signalé par son contrôle de santé, puis relancé | reprise en moins d'une minute |
| PostgreSQL | Theia indisponible (la réplique prend le relais si la panne dure) | reprise en quelques secondes |
| Elasticsearch, search-sync | recherche simplifiée faite par PostgreSQL ; rien d'autre ne s'arrête | index complété automatiquement |
| API | interface indisponible ; les traitements continuent (plusieurs réplicas : les autres répondent) | immédiat |
| Transcoder, indexer | leurs traitements attendent | arrêt normal (déploiement, redémarrage) du transcoder : travaux des workflows et envois rendus, repris aussitôt ; service tué en plein travail : reprise en 3 min |
| Moteur de workflows, lanceur FFmpeg | les jobs attendent | reprise en quelques secondes |
| Ingest | le flux n'est plus enregistré | la partie déjà enregistrée est gardée ; l'enregistrement reprend dans un second fichier |
| Worker entier, ou son réseau | aucun traitement ; dépôts acceptés | reprise en 3 min environ |
| **Manager entier** | **Theia est arrêté** : l'API, MinIO, Redis et la base y sont. Le service `guardian` prévient | reprise au redémarrage |

Un fichier abîmé échoue toujours tout de suite. Une panne qui dure n'est pas attendue sans fin : un travail de workflow ou un envoi est
abandonné après 8 interruptions, une tâche de fond après 30 (le rattrapage la reprend ensuite).

Vérifié par `scripts/pannes/pannes.py`, qui coupe un ou deux services au milieu de vrais traitements, dans une pile jetable :
[résultats](../scripts/pannes/RESULTS.md).

### Sauvegardes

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

**En ligne de commande** : `scripts/swarm.sh backup [--with-media]` (= `scripts/backup.sh`), **sur le nœud data** : dump PostgreSQL vérifié
(relu en entier) depuis le conteneur `mam_postgres`, archive du volume `mam_miniodata` avec `--with-media`,
rotation, fichiers 0600 dans `BACKUP_DIR` (`~/mam-backups`). Planification (cron du nœud data) :

```cron
30 2 * * *  cd /opt/mam && scripts/swarm.sh backup              >> ~/mam-backups/backup.log 2>&1
45 3 * * 0  cd /opt/mam && scripts/swarm.sh backup --with-media >> ~/mam-backups/backup.log 2>&1
30 3 * * *  cd /opt/mam && scripts/swarm.sh reindex --repair     >> ~/mam-backups/reindex.log 2>&1
```

La dernière ligne répare chaque nuit l'index de recherche (synchronisations abandonnées pendant une panne
d'Elasticsearch, documents en retard ou orphelins), sans interrompre la recherche.

⚠ Copier `~/mam-backups` hors du serveur. Elasticsearch et Redis n'ont pas besoin de sauvegarde : l'index se reconstruit
depuis PostgreSQL (`reindex`), Redis garde ses files sur disque et le travail perdu est remis en file depuis PostgreSQL.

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

### Restauration

Theia fonctionne : Paramètres → **Sauvegardes de la base** → **Restaurer**, avec aperçu et retour arrière
([installation, § 14](installation.md#14-sauvegarde-et-restauration)) ; travail fait par le service `db-backup`, la réplique
suit. Theia ne démarre plus : le script ci-dessous.

Sur le serveur de la base principale (`scripts/swarm.sh db-status`) :

```bash
scripts/swarm.sh restore --list             # sauvegardes présentes sur ce serveur
scripts/swarm.sh restore --test FICHIER     # essai dans une base jetable : à faire régulièrement, sans aucun risque
scripts/swarm.sh restore FICHIER            # restaure, puis relance les services
scripts/swarm.sh reindex
```

La sauvegarde est relue en entier, puis restaurée dans une base neuve pendant que Theia tourne ; elle ne remplace l'actuelle
qu'une fois complète. Un fichier abîmé ou une coupure en route ne change donc rien. L'ancienne base est gardée à côté
(`mam_avant_<date>`), et la réplique suit d'elle-même. Sauvegarde d'une autre version de Theia : `deploy prod` ensuite.
Médias : `docker run --rm -v mam_miniodata:/data -v ~/mam-backups:/b alpine tar xzf /b/mam-media-<date>.tar.gz -C /data`,
services arrêtés.

## 10. Supervision, logs, routage

- **Grafana** (`stack.monitoring.yml`) : 11 tableaux de bord (dont « Traces et relations entre services » : chaque Alloy route les traces vers ses pairs `tasks.alloy`) et 28 alertes communs à Compose ([observability.md](observability.md#supervision-grafana)) ; annotations « Alertes Theia » désactivées par défaut sur les graphiques (bouton en haut de
  chaque tableau) ; Prometheus découvre chaque réplica ; cAdvisor et node-exporter sur chaque nœud ; liens vers
  les logs (Loki) et les traces (Jaeger, consultées dans Grafana). Notifications : `MAM_ALERTMANAGER_CONFIG`
  (fichier hors dépôt) ; seuils : `MAM_RULES_THRESHOLDS`.
- **Logs** (`stack.logs.yml`) : Alloy sur chaque nœud → Loki (rétention `LOGS_RETENTION_DAYS`, audit `AUDIT_RETENTION_DAYS`, volume local du
  nœud `MAM_LOKI_NODE`) ; conteneurs de la pile et conteneurs FFmpeg ; label `service` = nom du service sans le
  préfixe `mam_`, label `node` = nœud. Consultation : Grafana, tableau de bord « Theia — Logs ». Aucun secret.
  Anciens secrets Kibana/Filebeat (`mam_kibana_*`, `mam_filebeat_password`, `mam_grafana_es_password`) : inutilisés,
  à retirer avec `docker secret rm` une fois la pile mise à jour.
- **Annuaire AD/LDAP** : configuré dans l'interface (aucun fichier de pile à modifier) ; les tâches `mam_api`
  (connexion des comptes de l'annuaire) et `mam_indexer` (synchronisation, une seule à la fois quel que soit le
  nombre de réplicas : verrou Redis) doivent joindre les contrôleurs de domaine en **636/tcp (LDAPS)** ou
  **389/tcp (StartTLS)** depuis le nœud app (le manager quand il y a des workers).
- **Ingest MXL** (`deploy/swarm/stack.mxl.yml`, ajouté par `scripts/swarm.sh` quand `MXL_DOMAIN` est renseigné dans
  `deploy/swarm/<env>.override.env`) : comme en Compose, **activé par défaut** par `scripts/install.sh --swarm`
  (domaine `/dev/shm/mxl` ; `--mxl-domain CHEMIN`, `--no-mxl`, choix mémorisé dans l'override ; une installation
  Compose migrée garde son choix). `scripts/swarm.sh build` construit alors l'image `mam-media-mxl:<tag>` (SDK MXL,
  20 à 40 min la première fois, cache partagé avec l'image Compose `mam-ingest-mxl`), copiée sur le seul worker de
  l'ingest. L'ingest prend cette image et monte le domaine **de son nœud** en lecture seule sur `/mxl`
  (`INGEST_CPUS` 4 / `INGEST_MEMORY` 2 Go par défaut : encodage d'un flux non compressé).
  - **Nœud de l'ingest** : MXL partage les flux en mémoire d'un seul serveur ; les applications MXL doivent tourner
    sur le nœud étiqueté `ingest` (nœud unique, ou **premier worker** avec `--worker`).
  - **L'api n'a pas besoin du domaine** : elle peut être sur un autre nœud (le manager). Le service d'ingest publie
    toutes les 3 s dans Redis le **catalogue** des domaines et des flux (`mam:ingest:mxl:catalog`) ; l'api
    (`MXL_CATALOG=1`, `MXL_DOMAINS=/mxl`) le lit au lieu du disque. Catalogue absent ou de plus de 20 s : page MXL
    « racine indisponible — service d'ingest MXL hors ligne », aucun flux proposé (jamais une liste périmée
    présentée comme à jour). Limite : seuls la racine et les domaines contenant des flux ou un `domain_def.json` sont
    sélectionnables (un dossier vide n'est pas publié).
  - **Domaine après un redémarrage** : Swarm refuse de démarrer une tâche dont la source d'un montage n'existe pas,
    et `/dev/shm` est vidé à chaque démarrage. Au déploiement, `swarm.sh` crée le dossier **sur le nœud de l'ingest**
    (par SSH si c'est un worker) et y écrit la règle `/etc/tmpfiles.d/mam-mxl.conf` (`d /dev/shm/mxl 0755 root root -`) :
    systemd le recrée au démarrage, avant Docker, au nom de root (un dossier d'utilisateur sous `/dev/shm` serait
    effacé par `RemoveIPC`). Sans systemd-tmpfiles : avertissement, recréer le dossier à la main après chaque
    redémarrage, sinon l'ingest ne démarre pas. Nœud de l'ingest hors de `MAM_WORKERS` : déploiement refusé.
  - Fichiers du domaine lisibles par l'utilisateur 10001, comme en Compose (docs/ingest.md, « MXL »).
- **Routage** : local, port de l'API publié en mode `host` sur le nœud qui l'exécute (l'API voit la vraie adresse du
  client) ; production, **Traefik** (seul point d'entrée, HTTP → HTTPS, TLS ≥ 1.2, délais de 1 h pour les dépôts
  volumineux). L'API ne croit `X-Forwarded-For` que s'il vient de `FORWARDED_ALLOW_IPS` : personne par défaut, le
  sous-réseau du réseau `mam-backend` en production (`MAM_BACKEND_SUBNET`, 10.231.0.0/16 par défaut, fixé à la
  création du réseau). Jamais `*` : tout client choisirait son adresse (limite de connexion par IP contournée, IP du
  journal d'audit falsifiée). Let's Encrypt n'est pas configuré : certificat fourni (`scripts/swarm.sh tls`), sinon
  auto-signé par une autorité locale (`secrets/tls/ca.pem`), créé et renouvelé par `deploy prod`.

## 11. Montée en charge

```bash
docker service scale mam_api=3 mam_indexer=2 mam_transcoder=3     # api/indexer : nœud app ; transcoder : nœud d'ingest
```

- Transcoder : plus de réplicas = plus de fils demandeurs, mais **jamais plus de 12** conteneurs FFmpeg au total ;
  augmenter `FFMPEG_MAX_CONTAINERS` (≤ 12 pour tout le cluster) et les ressources des workers, ou **ajouter un worker**
  (« Manager et workers ») : les 12 places se répartissent alors entre plusieurs machines.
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

**Retrait** : `scripts/swarm.sh rm` retire la pile et les storage-mounter (manager et worker) ; **volumes, secrets et configs sont
conservés**. Suppression définitive des données (irréversible, après sauvegarde) : `docker volume rm mam_pgdata
mam_miniodata mam_esdata mam_redisdata …` sur chaque nœud, `docker secret rm $(docker secret ls -q --filter label=mam=true)`,
puis `docker swarm leave --force`.

| Symptôme | Cause probable | Action |
|---|---|---|
| tâche `Pending`, « no suitable node » | étiquette `mam.data` / `mam.app` / `mam.media` / `mam.ingest` absente | `scripts/swarm.sh label …` ; `scripts/swarm.sh status` |
| tâche rejetée « bind source path does not exist » | dossier des montages absent sur le nœud | `scripts/swarm.sh deploy …` (le crée sur chaque nœud) |
| `deploy` affiche « démarrage : N service(s) en attente » puis « déploiement incomplet » | un service ne démarre pas dans le délai (`MAM_DEPLOY_TIMEOUT`, 900 s) ; son erreur, un extrait de ses logs, la **cause probable** et le **remède** sont affichés | suivre le remède ; sinon `docker service ps NOM --no-trunc`, `docker service logs NOM`. Un service global sans nœud éligible (`transcoder-extra` avec un seul worker, `0/0`) n'est jamais attendu |
| `deploy` échoue : « NOM tourne sur IMAGE:ANCIEN au lieu de NOUVEAU (rollback_completed…) » | la nouvelle tâche a échoué pendant la surveillance de la mise à jour et Swarm est revenu à l'ancienne version (ex. : service démarré pendant le redémarrage de PostgreSQL) ; l'ancienne tâche tourne, le déploiement n'affiche plus OK | cause : `docker service ps NOM --no-trunc` ; relancer : `docker service update --image IMAGE:NOUVEAU NOM` (commande affichée). L'ingest attend désormais PostgreSQL au démarrage au lieu de quitter L'API (`python -m mam.waitdb`, jusqu'à `WAIT_DB_SECONDS` = 180 s) et l'ingest attendent PostgreSQL au démarrage. |
| `deploy` s'arrête avant le délai : « NOM échoue en boucle (3 tâches en échec depuis le déploiement) » | plantage en boucle pour une cause reconnue (mot de passe de la base, image absente, instruction CPU…) : inutile d'attendre 15 min | cause et remède affichés ; `scripts/swarm.sh status` refait le même diagnostic à tout moment |
| api, ingest, search-sync en échec : « password authentication failed for user "mam" » | secrets régénérés (`scripts/swarm.sh secrets` après leur suppression) alors que le volume `mam_pgdata` garde le mot de passe de sa création | `scripts/pg-password.sh` sur le nœud data (aligne la base sur le secret actuel), puis `docker service update --force mam_api mam_ingest mam_search-sync` et `scripts/swarm.sh setup` ; ou remettre les secrets d'origine (`secrets --from-env`) |
| `ffmpeg-launcher` en échec, « Permission denied » sur le socket Docker | groupe `docker` de numéro différent entre manager et worker | relancer `scripts/install.sh --swarm --worker …` (lit le groupe sur les workers) ou `DOCKER_GID=<stat -c %g /var/run/docker.sock du worker>` dans `local.override.env`, puis `deploy` |
| worker : « ne joint pas IP:2377/tcp » à l'installation | pare-feu entre les nœuds | ouvrir 2377/tcp, 7946/tcp+udp, 4789/udp entre les nœuds |
| stockage « worker : erreur — principal injoignable » ou « MOUNTER_PEER_TOKEN refusé » | storage-mounter du manager arrêté, ou jeton différent | `sudo -E scripts/swarm.sh mounter`, puis `sudo -E scripts/swarm.sh worker-mounter USER@HÔTE` (recopie le jeton) |
| stockage monté sur le manager seulement | export NFS / pare-feu du NAS limité au manager | autoriser l'adresse du worker sur le NAS ; l'état se met à jour seul |
| `secret not found` au déploiement | secrets non créés (dont `mam_secret_key` après une mise à jour) | `scripts/swarm.sh secrets` |
| écran Annuaire : « MAM_SECRET_KEY absente » | secret `mam_secret_key` non monté (pile antérieure) | `scripts/swarm.sh secrets`, puis `deploy` |
| comptes de l'annuaire : « annuaire injoignable » | flux 636/389 bloqué depuis le nœud app (manager) | pare-feu ; « Tester la connexion » sur l'écran Annuaire |
| `No such image` sur un autre nœud | images non copiées | `scripts/swarm.sh push-images USER@HÔTE` (ou `MAM_REGISTRY`, `build`) |
| transcoder : « lanceur de conteneurs FFmpeg injoignable » | lanceur absent du nœud, ou socket `launchersock` non partagé | `docker service ps mam_ffmpeg-launcher` (un par nœud media) ; `docker volume inspect mam_launchersock` sur le nœud |
| tous les services injoignables d'un coup, worker « failed to resolve host 'postgres' », nœud fedora absent de Grafana | manager portable mis en veille (capot fermé) : la base, l'API et le réseau overlay s'arrêtent avec lui | désactiver la veille du manager (`sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target`, `HandleLidSwitch=ignore` dans `/etc/systemd/logind.conf.d/`) ; câble Ethernet plutôt que Wi-Fi ; adresse fixe (Swarm) |
| api redémarre en boucle au premier démarrage | base pas encore prête | normal quelques secondes ; sinon `docker service logs mam_api` |
| stockage SMB/NFS en erreur | storage-mounter absent ou hors du réseau | `scripts/swarm.sh mounter` (manager), `worker-mounter` (worker) ; `docker logs mam-storage-mounter-1` sur le nœud |
| jobs FFmpeg en attente | 12 conteneurs actifs ou ressources du nœud | tableau « FFmpeg » de Grafana ; `docker ps --filter label=mam.ffmpeg-job` |
| Grafana sans métriques Elasticsearch / PostgreSQL | `setup` non lancé | `scripts/swarm.sh setup` |
| Grafana sans logs | Alloy absent d'un nœud, ou Loki arrêté | `docker service ps mam_alloy mam_loki` |

Diagnostic : `scripts/swarm.sh status`, `docker service ps mam_<service> --no-trunc`, `docker service logs -f mam_<service>`.

### Consulter PostgreSQL, Redis et Elasticsearch

Aucun port de données n'est publié : on entre dans le conteneur du service, **sur le nœud data** (celui qui
l'exécute : `docker service ps mam_postgres`). Fonction d'aide (bash) :

```bash
c() { docker ps -q -f label=com.docker.swarm.service.name=mam_$1 | head -1; }
```

**PostgreSQL** (connexion locale du conteneur, sans mot de passe) :

```bash
docker exec -it $(c postgres) psql -U mam -d mam             # \dt tables, \d assets structure, \q quitter
docker exec $(c postgres) psql -U mam -d mam -c "SELECT id, title, status FROM assets ORDER BY created_at DESC LIMIT 10;"
docker exec $(c postgres) psql -U mam -d mam -c "SELECT * FROM alembic_version;"   # version du schéma
```

**Redis** (files de tâches, états des workers et de l'ingest) :

```bash
docker exec -it $(c redis) redis-cli          # SCAN 0 MATCH mam:* COUNT 100 ; TYPE <clé> ; INFO memory ; DBSIZE
```

Lecture selon le type de la clé : `GET`, `HGETALL`, `LRANGE <clé> 0 -1`, `XRANGE <clé> - + COUNT 10` (flux),
`SMEMBERS`. Clés utiles : `mam:worker:*` (workers actifs), `mam:ingest:*` (ingest, catalogue MXL),
`mam:media:*` (jetons média). Préférer `SCAN` à `KEYS` sur une base chargée.

**Elasticsearch** (mot de passe lu dans le secret, dans le conteneur : jamais affiché ni passé en argument sur l'hôte) :

```bash
es() { docker exec $(c elasticsearch) sh -c "curl -s -u \"elastic:\$(cat /run/secrets/es_password)\" 'localhost:9200$1'"; }
es '/_cat/indices?v'                           # index (alias de recherche : mam-assets)
es '/_cluster/health?pretty'
es '/mam-assets/_search?pretty&size=3'         # quelques documents
es '/mam-assets/_search?pretty&q=title:mire'   # recherche
```

**Précautions** : ces accès agissent directement sur la production, hors de Theia et de son journal d'audit.
Lire d'abord ; avant toute correction (`UPDATE` / `DELETE`, `DEL` / `FLUSHALL`, suppression d'index), sauvegarder
(`scripts/swarm.sh backup`). Index de recherche faux ou incomplet : ne pas le corriger à la main,
`scripts/swarm.sh reindex --repair` le reconstruit depuis PostgreSQL (source de vérité). Logs de ces services :
`docker service logs mam_postgres` (`mam_redis`, `mam_elasticsearch`) ou Grafana, tableau « Logs ».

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
façon liés au nœud média ; la limite de 12 transcodages est déjà appliquée par Redis et le lanceur, sans
ordonnanceur de batch. Swarm réutilise les fichiers Compose, les images et les compétences existantes et ajoute
ce qui manquait (secrets, configs immuables, mises à jour progressives avec retour arrière, placement, redémarrage)
pour une complexité opérationnelle minimale. Nomad deviendrait pertinent si le transcodage devait s'étaler sur
de nombreux nœuds hétérogènes avec planification fine par ressources (GPU, files prioritaires) : ce serait une
migration à part entière (HCL, Consul/Vault, échange des fichiers par S3), **non engagée sans validation**.
