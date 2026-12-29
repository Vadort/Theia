# Déploiement avec Docker Swarm

[← Retour au README](../README.md)

Installer Theia **sur plusieurs serveurs**, ou **en HTTPS**. Pour un seul serveur sans HTTPS, Docker Compose suffit : [installation.md](installation.md).

| Je veux… | Section |
|---|---|
| comprendre qui fait quoi | [Comment c'est réparti](#comment-cest-réparti) |
| installer avec un ou plusieurs workers | [Manager et workers](#manager-et-workers) |
| passer en HTTPS | [Production en HTTPS](#production-en-https) |
| mettre à jour ou revenir en arrière | [Mises à jour](#mises-à-jour) |
| savoir quoi faire en cas de panne | [Réplique de PostgreSQL](#réplique-de-postgresql), [Quand un service s'arrête](#quand-un-service-sarrête) |
| sauvegarder ou restaurer | [Sauvegarde et restauration](#sauvegarde-et-restauration) |
| comprendre une erreur | [Dépannage](#dépannage) |

## Comment c'est réparti

```
   navigateur ──▶  MANAGER (étiquettes data, app)
                   base, fichiers, recherche, files d'attente
                   api, indexer, search-sync, db-backup, supervision, traefik
                        ▲
                        │ réseau privé du cluster
                        ▼
   flux SRT ────▶  WORKER 1 (étiquettes media, ingest)
                   transcoder, conteneurs FFmpeg, ingest, workflow, guardian
                   réplique de la base

                   WORKERS 2 à 4, facultatifs (étiquette media)
                   transcoder-extra, conteneurs FFmpeg
```

- **Le manager** porte les données et l'interface. **Les workers** font le travail lourd : l'interface reste fluide pendant les transcodages.
- **24 conteneurs FFmpeg au plus par worker**, places GPU comprises, selon ses ressources.
- Un seul serveur peut porter toutes les étiquettes : `scripts/install.sh --swarm`.
- Chaque nœud monte lui-même les stockages SMB / NFS, avec `storage-mounter`, en dehors de Swarm.

**Limites** : 4 workers au plus et un seul nœud d'ingest. Seule la base a une réplique : si le manager s'arrête, Theia s'arrête.

**Testé** : un cluster de deux nœuds en service, HTTPS avec certificat auto-signé, et un cluster d'essai de trois nœuds. **Pas testé** : plus de trois nœuds, un registre
d'images, un vrai flux MXL en Swarm.

## Manager et workers

Exemple : manager `192.168.1.73`, worker `192.168.1.173`, utilisateur `mam`. Tout se lance **depuis le manager**, sauf mention contraire.

| Étape | Commande |
|---|---|
| 1. SSH par clé | `ssh-copy-id mam@192.168.1.173` |
| 2. Carte NVIDIA, s'il y en a une | `ssh mam@192.168.1.173 nvidia-smi` |
| 3. Pare-feu, sur **chaque** nœud | `sudo scripts/firewall.sh` |
| 4. Installation | `sudo -E scripts/install.sh --swarm --worker mam@192.168.1.173` |
| 5. Vérification | `scripts/swarm.sh verify` |

Pour deux workers : répéter `--worker`. Le premier reçoit les flux SRT et RTMP.

**Prérequis de chaque nœud** : Docker Engine 26 ou plus, même type de processeur, modules `cifs` et `nfs`, adresse IP fixe, **veille désactivée**.

### 1. SSH

```bash
sudo systemctl enable --now sshd                      # sur le worker (Debian, Ubuntu : ssh)
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519      # sur le manager, si aucune clé
ssh-copy-id mam@192.168.1.173
ssh -o BatchMode=yes mam@192.168.1.173 hostname       # doit répondre sans mot de passe
```

### 2. Carte NVIDIA

La carte sert **sur le worker**. Installer son pilote, redémarrer, vérifier :

```bash
sudo ubuntu-drivers install     # Ubuntu ; Fedora : akmod-nvidia (RPM Fusion) ; Arch : nvidia
sudo reboot
nvidia-smi                      # doit lister la carte
```

Le script installe ensuite la prise en charge par Docker, après accord. Sans carte, le worker travaille sur son processeur.

**Carte ancienne (Pascal : Quadro P4000, GTX 10xx)** : pilote **580** au plus, sans `-open`. Les versions 590 et suivantes ne la gèrent plus.
Sur Ubuntu Server :

```bash
sudo apt install linux-headers-generic nvidia-headless-580-server nvidia-utils-580-server libnvidia-encode-580-server
sudo reboot
```

<details>
<summary><code>nvidia-smi</code> ne joint pas le pilote</summary>

```bash
lspci -nnk | grep -iA3 nvidia   # rien : carte non vue ; dans une VM, l'attribuer (passthrough PCI)
sudo dkms status                # attendu : nvidia…, noyau de « uname -r », installed
sudo modprobe nvidia            # « Key was rejected by service » : Secure Boot, à désactiver
```

Pilote installé mais pas encore chargé : redémarrer le worker.

</details>

<details>
<summary>Le script affiche « GPU NVIDIA : sur WORKER : installer nvidia-container-toolkit… »</summary>

La prise en charge par Docker n'a pas pu être installée. `nvidia-smi` doit déjà répondre. **Sur le worker** (Debian, Ubuntu) :

```bash
sudo apt install -y curl gnupg
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
  | sudo gpg --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt update && sudo apt install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
docker run --rm --runtime=nvidia --gpus all ubuntu nvidia-smi   # doit lister la carte
```

Arch : `sudo pacman -S nvidia-container-toolkit`, puis les trois dernières commandes.

Relancer ensuite `scripts/install.sh --swarm` **sur le manager**, avec la liste complète des `--worker` : lui seul active la carte dans Theia et
l'essaie. Configuration, secrets et données sont conservés.

</details>

### 3. Pare-feu avec ufw

`scripts/firewall.sh` pose quelques questions, montre les règles, puis attend « oui ». `--dry-run` les affiche seulement.

| Entre | Ports |
|---|---|
| tous les nœuds | 2377/tcp, 7946/tcp et udp, 4789/udp, 22/tcp |
| utilisateurs → manager, en local | 8000/tcp, 3000/tcp |
| utilisateurs → manager, en HTTPS | 80/tcp, 443/tcp, et 3000/tcp, 8443/tcp avec l'accès par adresse IP |
| émetteurs SRT → premier worker | 9000-9003/udp |
| émetteurs RTMP → premier worker | 1935-1938/tcp (RTMP non chiffré : réseau interne ; ou RTMPS) |
| serveur de rédaction → premier worker | 10540/tcp, 10541/tcp (MOS, sans chiffrement), ouverts à sa seule adresse : question du script, ou `--newsroom IP` |

⚠ Ne jamais ouvrir 2377, 7946 ni 4789 sur Internet.

**En sortie**, les workers joignent les destinations (SFTP, FTP, S3, TAMS) ; tous les nœuds joignent les NAS ; le manager joint l'annuaire (636 ou 389). Le NAS doit
donc accepter l'adresse **de chaque nœud**.

### 4. Installation

Le script crée le cluster après accord, fait entrer les workers, règle la capacité sur le plus petit d'entre eux, construit et copie les images, crée les secrets,
déploie, puis essaie vraiment la carte graphique. Il affiche à la fin les adresses et le **code d'installation** (à revoir avec `scripts/swarm.sh setup-code`).

<details>
<summary>Le worker n'entre pas dans le cluster</summary>

```bash
docker swarm join-token worker                          # sur le manager : affiche la commande à copier
docker swarm join --token SWMTKN-1-… 192.168.1.73:2377  # sur le worker
docker node ls                                          # sur le manager : « Ready »
sudo -E scripts/install.sh --swarm --worker mam@192.168.1.173    # reprend la suite
docker swarm join-token --rotate worker                 # change le jeton utilisé
```

</details>

### Ajouter ou retirer un worker

- **Ajouter** : relancer `scripts/install.sh --swarm` avec la liste **complète** des `--worker`.
- **Retirer** un worker supplémentaire :

```bash
scripts/swarm.sh unlabel WORKER media                                                      # sur le manager
docker compose -f ~/.mam-node/storage-mounter.yml down && docker swarm leave               # sur le worker
docker node rm WORKER                                                                      # sur le manager
```

Retirer aussi son adresse de `MAM_WORKERS` dans `deploy/swarm/local.override.env`.

### Options propres à Swarm

| Option | Défaut | Effet |
|---|---|---|
| `--replicas` | 2 | nombre d'API ; en local, une par nœud `app` au plus |
| `--worker-replicas` | 1 | nombre d'indexer et de transcoder |
| `--ffmpeg-max` | 4, ou 6 par worker avec plusieurs workers | conteneurs FFmpeg sur processeur, total des workers |

Les autres : [installation.md](installation.md#options-les-plus-utiles). Les réglages sont écrits dans `deploy/swarm/mam.env` et `deploy/swarm/local.override.env`.

Autres réglages, dans `deploy/swarm/production.env` :

| Variable | Rôle |
|---|---|
| `API_REPLICAS`, `INDEXER_REPLICAS`, `TRANSCODER_REPLICAS` | nombre d'exemplaires de chaque service (2 dans l'exemple) |
| `API_CPUS` | processeurs que chaque exemplaire de l'API peut prendre |
| `MAM_REGISTRY` | registre d'images joignable par toutes les machines ; vide : images copiées sur le worker |
| `MAM_STORAGE_ROOT` | dossier des montages SMB / NFS, le même sur chaque machine (`/srv/mam/storages`) |
| `MAM_HOST_IPS` | adresses IP par lesquelles ouvrir Theia, inscrites dans le certificat auto-signé |

## Production en HTTPS

```bash
sudo -E scripts/install.sh --https theia.av --worker mam@192.168.1.173
```

ou répondre « production » à la première question du script. Le nom doit mener au manager, par le DNS ou le fichier `hosts` des postes.

| Accès | Local | Production |
|---|---|---|
| Theia | `http://IP_MANAGER:8000` | `https://MAM_HOST`, et `https://IP_MANAGER` |
| Grafana | `http://IP_MANAGER:3000` | `https://GRAFANA_HOST`, et `https://IP_MANAGER:3000` |
| Traefik | — | `https://traefik.MAM_HOST`, et `https://IP_MANAGER:8443` |
| SRT | `srt://IP_WORKER_1:9000` à `9003` | idem |
| RTMP | `rtmp://IP_WORKER_1/live` (1935), puis `:1936` à `:1938` | idem, et `rtmps://` avec le port |

`--https-ip off` retire l'accès par adresse IP. `--no-https` revient en local. Avec firewalld :
`firewall-cmd --permanent --add-service=http --add-service=https`, puis `firewall-cmd --reload`.

### Certificat

| Cas | Que faire |
|---|---|
| **Aucun certificat** | Theia en crée un et le renouvelle à chaque déploiement. Importer `secrets/tls/ca.pem` dans les navigateurs, une fois |
| **Certificat fourni** | `--tls-cert chaine.pem --tls-key cle.pem` ; plus tard : `scripts/swarm.sh tls chaine.pem cle.pem`, puis `scripts/swarm.sh deploy prod` |
| **Appareils Apple** | ils refusent plus de 825 jours : `MAM_TLS_DAYS=825` dans `deploy/swarm/production.env`, puis `scripts/swarm.sh tls --self-signed` et `deploy prod` |

Let's Encrypt n'est pas pris en charge.

### Activer ou désactiver HTTPS

Paramètres → Connexions → **HTTPS** (administrateurs), sur une installation en production. Pris en compte en quelques secondes, sans redéployer.

| Réglage | Effet |
|---|---|
| **Activé** (défaut) | `http://` est renvoyé vers `https://` |
| **Désactivé** | Theia répond aussi en `http://`, par son nom et par son adresse IP, sans certificat à installer |

- ⚠ Désactivé, mots de passe et médias circulent en clair : réseau interne seulement.
- `https://` répond toujours : le réglage peut être rétabli depuis cette adresse. Grafana et Traefik restent en HTTPS.
- Un navigateur peut avoir retenu l'ancienne redirection : s'il revient à `https://`, vider son cache.
- Installation locale (Compose, ou Swarm avec `--no-https`) : HTTPS n'est pas installé. L'ajouter : `scripts/install.sh --https NOM`.

## Commandes utiles

```bash
scripts/swarm.sh status                            # nœuds, services, erreurs et leur cause probable
scripts/swarm.sh verify                            # contrôle complet
docker service logs -f mam_api                     # logs d'un service
docker service ps mam_api --no-trunc               # pourquoi il ne démarre pas
scripts/swarm.sh reindex --repair                  # réparer la recherche
docker service scale mam_api=3                     # plus d'API
```

## Arrêter et relancer le cluster

Pour défaire le cluster (machine à libérer, à déplacer ou à réinstaller) sans perdre les données. Sur le manager, Theia en marche :

```bash
scripts/swarm.sh stop-cluster                      # enregistre les secrets, arrête Theia, défait le cluster
scripts/swarm.sh start-cluster                     # recrée le cluster et relance Theia, même version, mêmes rôles
```

- **Médias, bases et images restent** sur chaque machine. Les enregistrements et encodages en cours sont interrompus.
- Quitter un cluster efface ses secrets. `stop-cluster` les enregistre d'abord dans `secrets/cluster`, **en clair**, lisibles par vous seul.
  ⚠ **Copier ce dossier en lieu sûr** : sans lui, la base et les mots de passe enregistrés ne se rouvrent plus.
- Rien n'est arrêté si un secret est illisible, si un worker ne répond pas, ou si d'autres services tournent sur ce cluster.
- Une commande interrompue se relance : elle reprend où elle en était.
- Le serveur a changé d'adresse : `scripts/swarm.sh start-cluster --advertise-addr NOUVELLE_IP`. En production, corriger aussi `MAM_HOST_IPS`.

<details>
<summary>Cluster défait sans <code>stop-cluster</code>, secrets gardés dans un fichier</summary>

Le fichier contient une ligne `VARIABLE=valeur` par secret, avec les noms d'un `.env` Compose (`POSTGRES_PASSWORD`, `MAM_SECRET_KEY`…).

```bash
docker swarm init --advertise-addr IP_DU_SERVEUR
scripts/swarm.sh secrets --from-env FICHIER        # AVANT l'installation
sudo -E scripts/install.sh --https NOM --worker USER@WORKER
```

Sans ce fichier, `secrets` refuse d'inventer des mots de passe tant qu'une base existe : elle deviendrait illisible.

</details>

## Mises à jour

```bash
scripts/upgrade.sh --check                         # nouveautés disponibles et état actuel ; ne change rien
scripts/upgrade.sh                                 # mise à jour complète, après confirmation
scripts/upgrade.sh --test                          # tester l'installation, à tout moment
scripts/upgrade.sh --rollback                      # revenir à la version d'avant
```

À lancer sur le manager qui porte la base, dans un moment calme. La mise à jour contrôle l'installation, sauvegarde la base,
récupère la version, construit les images, migre la base, remplace les services un par un, puis teste le résultat.

- **Le test** suit le parcours d'un utilisateur : connexion, dépôt d'une vidéo de 2 secondes, analyse, vignette, proxy, recherche,
  suppression. Il efface tout ce qu'il a créé et ne lance aucun workflow.
- Un service qui ne démarre pas revient tout seul à sa version précédente, et la commande le signale.
- Les travaux en cours sont rendus, puis repris.
- **Le retour en arrière** remet aussi la base dans son ancienne structure, après une nouvelle sauvegarde. Il ne remonte que d'une
  mise à jour ; au-delà, restaurer une sauvegarde.

**Libérer de la place** : chaque version laisse environ 6 Go d'images sur chaque nœud. La version en service et la précédente sont gardées.

```bash
scripts/swarm.sh clean                             # ce qui serait supprimé, sur le manager et les workers
scripts/swarm.sh clean --apply                     # le supprimer
```

<details>
<summary>Faire les mêmes étapes à la main</summary>

```bash
scripts/swarm.sh backup                            # 1. sauvegarder
git pull                                           # 2. nouvelle version
scripts/swarm.sh build                             # 3. images
scripts/swarm.sh secrets                           # 4. secrets ajoutés depuis ; ne change pas les autres
scripts/swarm.sh migrate                           # 5. base
scripts/swarm.sh deploy prod                       # 6. mise à jour, service par service (ou : deploy local)
scripts/swarm.sh verify                            # 7. contrôle
```

Revenir en arrière : `MAM_TAG=ANCIEN_COMMIT scripts/swarm.sh deploy prod`. Si la base a changé de structure, restaurer la sauvegarde.

</details>

<details>
<summary>Installation très ancienne : PostgreSQL 16 ou Redis 7.4</summary>

`deploy` refuse de continuer tant que la migration n'est pas faite. Une seule fois, sur le nœud de la base :

```bash
scripts/swarm.sh backup
scripts/swarm.sh rm                                # données et secrets gardés
scripts/upgrade-datastores.sh                      # copie les anciens volumes, migre et vérifie
git pull && scripts/swarm.sh build && scripts/swarm.sh deploy prod
```

Retour : `scripts/swarm.sh rm`, `scripts/upgrade-datastores.sh --rollback`, puis l'ancienne version. Après quelques jours sans souci :
`docker volume rm mam_pgdata_pre_upgrade mam_redisdata_pre_upgrade`.

</details>

### Migrer depuis Compose

Sur le même serveur, les données sont reprises telles quelles.

```bash
scripts/backup.sh --with-media
sudo -E scripts/swarm.sh secrets --from-env .env   # après docker swarm init : reprend les MÊMES mots de passe
docker compose down                                # sans -v !
scripts/install.sh --swarm
```

Retour : `scripts/swarm.sh rm`, puis `docker compose up -d`.

## Réplique de PostgreSQL

Dès qu'il y a un worker, une seconde base y recopie la première en continu. `POSTGRES_REPLICA=off` s'en passe.

| Panne | Ce qui se passe |
|---|---|
| PostgreSQL en panne sur le manager | la réplique prend le relais **toute seule** |
| l'ancienne base revient | elle devient la réplique |
| **machine** du manager éteinte ou coupée | **rien d'automatique** : c'est à vous de décider |
| réplique ou worker en panne | Theia continue ; la réplique rattrape son retard au retour |

Pourquoi pas de bascule automatique quand la machine disparaît ? Vue du worker, une machine en veille ressemble à une machine morte. Deux bases principales en même temps
donneraient des données différentes.

```bash
scripts/swarm.sh db-status         # qui est la base principale, quel retard
scripts/swarm.sh db-switchover     # échanger les rôles proprement
scripts/swarm.sh db-promote        # machine perdue : la réplique prend sa place
```

⚠ **La réplique n'est pas une sauvegarde** : une suppression par erreur y est recopiée aussitôt.

### Promouvoir la réplique à la main

Seulement si la **machine** de la base principale est perdue.

1. **Vérifier qu'elle est vraiment éteinte**, et pas seulement en veille ou débranchée. Dans le doute, l'éteindre.
2. Depuis un manager encore en marche : `scripts/swarm.sh db-promote`. S'il n'y en a plus, sur le worker :

   ```bash
   docker exec $(docker ps -q -f name=mam_postgres-replica) bash /etc/theia/ha.sh status
   docker exec $(docker ps -q -f name=mam_postgres-replica) bash /etc/theia/ha.sh promote
   ```

3. Au retour de l'ancienne machine, sa base devient la réplique. `scripts/swarm.sh db-switchover` pour revenir dessus.

Avec un seul manager, cela sauve la base mais **ne relance pas Theia** : l'API et les fichiers étaient sur la machine perdue. Si elle peut redémarrer vite, mieux vaut
attendre. Les toutes dernières écritures peuvent manquer.

## Quand un service s'arrête

Docker le relance, et ce qui était en cours reprend tout seul, sans doublon.

| Perdu | Pendant la panne | Au retour |
|---|---|---|
| Redis | dépôts acceptés, traitements en attente | quelques secondes ; un média déposé pendant la panne : 3 à 4 min |
| MinIO | ni dépôt ni lecture | moins d'une minute |
| PostgreSQL | Theia indisponible, puis relais de la réplique | quelques secondes |
| Elasticsearch, `search-sync` | recherche plus simple | se complète tout seul |
| `api` | interface indisponible, traitements en cours | immédiat |
| `transcoder`, `indexer` | travaux en attente | immédiat après un arrêt normal, 3 min après un plantage |
| `workflow`, `ffmpeg-launcher` | jobs en attente | quelques secondes |
| `ingest` | flux non enregistré | le début est gardé ; la suite va dans un second fichier |
| worker entier | aucun traitement, dépôts acceptés | 3 min environ |
| **manager entier** | **Theia est arrêté** ; `guardian` prévient | au redémarrage |

Ces pannes ont été essayées pendant de vrais traitements : [résultats](../scripts/pannes/RESULTS.md).

## Sauvegarde et restauration

Tout se fait dans Paramètres → **Sauvegardes de la base**, comme avec Compose : [installation.md](installation.md#sauvegarde-et-restauration). La copie locale est
sur le manager, dans `/srv/DB_PGSQL/BACKUP`.

**Quand Theia ne démarre plus**, sur le serveur de la base principale :

```bash
scripts/swarm.sh restore --list                    # sauvegardes présentes
scripts/swarm.sh restore --test FICHIER            # essai sans risque
scripts/swarm.sh restore FICHIER                   # restaurer
scripts/swarm.sh reindex
```

La réplique suit d'elle-même. Si la sauvegarde vient d'une autre version de Theia, lancer ensuite `scripts/swarm.sh deploy prod`.

**Programmer aussi les médias**, sur le nœud des données :

```cron
45 3 * * 0  cd /opt/mam && scripts/swarm.sh backup --with-media >> ~/mam-backups/backup.log 2>&1
30 3 * * *  cd /opt/mam && scripts/swarm.sh reindex --repair    >> ~/mam-backups/reindex.log 2>&1
```

Copier `~/mam-backups` **hors du serveur**.

## Secrets

Swarm garde les secrets chiffrés : ils ne se relisent pas et ne se modifient pas. Pour en changer un, on en crée un nouveau. Exemple :

```bash
printf '%s' 'NOUVELLE_VALEUR' | docker secret create mam_launcher_token_v2 -
echo 'MAM_SECRET_LAUNCHER_TOKEN=mam_launcher_token_v2' >> deploy/swarm/production.env
scripts/swarm.sh deploy prod
docker secret rm mam_launcher_token
```

| Secret | À savoir |
|---|---|
| base, Elasticsearch, MinIO | changer **d'abord** le mot de passe dans le service, puis le secret ; pour la base, aussi `mam_database_url` et `/etc/mam/secrets/database_url` |
| `mam_secret_key` | à garder à part ; [ce qu'il faut ressaisir s'il change](installation.md#cle-des-secrets) |
| Grafana | `scripts/install.sh --reset-grafana-credentials` |
| Traefik | `scripts/swarm.sh dashboard-password`, puis `deploy prod` |
| certificat | [Certificat](#certificat) |

**Secrets effacés puis recréés** : la base garde l'ancien mot de passe. L'aligner avec `scripts/pg-password.sh`, puis `scripts/swarm.sh setup`.

## Ingest MXL

Bêta, activé par défaut (`--no-mxl` s'en passe). Les applications MXL doivent tourner **sur le nœud d'ingest**, le premier worker, car MXL partage la mémoire d'un seul
serveur. Le déploiement y crée `/dev/shm/mxl` et le fait recréer à chaque démarrage. Le reste : [installation.md](installation.md#ingest-mxl).

## Consulter les données

⚠ Ces accès agissent directement sur la production, sans passer par le journal d'audit. **Lire seulement** ; sauvegarder avant toute correction.

Sur le nœud des données :

```bash
c() { docker ps -q -f label=com.docker.swarm.service.name=mam_$1 | head -1; }

docker exec -it $(c postgres) psql -U mam -d mam        # \dt : tables ; \q : quitter
docker exec -it $(c redis) redis-cli                    # SCAN 0 MATCH mam:* COUNT 100

es() { docker exec $(c elasticsearch) sh -c "curl -s -u \"elastic:\$(cat /run/secrets/es_password)\" 'localhost:9200$1'"; }
es '/_cat/indices?v'
es '/mam-assets/_search?pretty&q=title:mire'
```

Une recherche fausse ne se corrige pas à la main : `scripts/swarm.sh reindex --repair`.

## Dépannage

**Par où commencer** : `scripts/swarm.sh status`. Il refait le diagnostic et donne la cause probable.

### Déploiement

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| « déploiement incomplet », « échoue en boucle » | un service ne démarre pas | suivre le remède affiché |
| « tourne sur ANCIEN au lieu de NOUVEAU » | le nouveau service a échoué, retour automatique | `docker service ps NOM --no-trunc`, puis relancer la commande affichée |
| « no suitable node » | étiquette manquante | `scripts/swarm.sh label NŒUD …` |
| « bind source path does not exist » | dossier absent sur un nœud | relancer `scripts/swarm.sh deploy` |
| « secret not found » | secret ajouté par une mise à jour | `scripts/swarm.sh secrets` |
| « No such image » sur un nœud | image non copiée | `scripts/swarm.sh push-images USER@WORKER` |
| « password authentication failed » | secrets recréés, ancienne base | `scripts/pg-password.sh`, puis `scripts/swarm.sh setup` |

### Workers

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| « ne joint pas IP:2377 » | pare-feu | ouvrir les [ports entre nœuds](#3-pare-feu-avec-ufw) |
| SSH attend sans fin | pare-feu du worker | y autoriser le port 22 depuis le manager |
| « valid join token is necessary » | jeton non transmis | [Installation](#4-installation), bloc dépliant |
| lanceur : « Permission denied » sur Docker | groupe `docker` différent | relancer `scripts/install.sh --swarm --worker …` |
| « lanceur injoignable » | lanceur absent du nœud | `docker service ps mam_ffmpeg-launcher` |
| **tout tombe d'un coup** | manager en veille (portable fermé) | désactiver la veille, adresse fixe, câble réseau |

### Stockages et supervision

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| stockage monté sur le manager seulement | le NAS n'accepte pas le worker | y autoriser son adresse |
| « principal injoignable », « jeton refusé » | services de montage désaccordés | `sudo -E scripts/swarm.sh mounter`, puis `… worker-mounter USER@WORKER` |
| Grafana sans mesures de la base ou de la recherche | comptes de lecture absents | `scripts/swarm.sh setup` |
| Grafana sans logs | Alloy ou Loki arrêté | `docker service ps mam_alloy mam_loki` |

## Retirer Theia

`scripts/swarm.sh rm` arrête tout et **garde les données**.

Pour défaire aussi le cluster, données gardées : [`stop-cluster`](#arrêter-et-relancer-le-cluster).

Pour tout effacer, sans retour possible, sur chaque nœud : supprimer les volumes `mam_*`, puis `docker swarm leave --force`.

## Pour aller plus loin

**Fichiers** (`deploy/swarm/`)

| Fichier | Contenu |
|---|---|
| `stack.yml` | les services communs |
| `stack.replica.yml` | la réplique de la base |
| `stack.logs.yml`, `stack.monitoring.yml` | logs et supervision |
| `stack.local*.yml` | accès direct, sans HTTPS |
| `stack.prod*.yml` | Traefik et HTTPS |
| `stack.mxl.yml` | ingest MXL |
| `stack.aspera.yml` | client IBM Aspera, avec `ASPERA_DIR` |
| `node/storage-mounter.yml` | montage SMB / NFS, un par nœud |

`scripts/swarm.sh render local` (ou `prod`) affiche le résultat final sans rien déployer.

**Sécurité**

- Aucun port de données n'est publié ; en production, le réseau du cluster est chiffré.
- L'API ne croit l'adresse annoncée par un intermédiaire que si elle vient du réseau de Traefik (`FORWARDED_ALLOW_IPS`). Ne jamais y mettre `*`.
- Entre services, les liaisons vers Elasticsearch, Redis et MinIO ne sont pas en TLS : garder les nœuds sur un réseau de confiance.

**Pourquoi Swarm** : intégré à Docker, il reprend les fichiers Compose et suffit pour un à cinq serveurs. Un orchestrateur plus lourd n'aurait d'intérêt que pour un grand
parc, au prix d'une exploitation bien plus complexe.
