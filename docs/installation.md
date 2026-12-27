# Installation et exploitation

[← Retour au README](../README.md)

Installer Theia **sur un serveur, avec Docker Compose**, puis le faire vivre : mises à jour, sauvegardes, dépannage.
Pour plusieurs serveurs ou pour HTTPS : [deployment.md](deployment.md).

| Je veux… | Section |
|---|---|
| installer | [Prérequis](#prérequis), puis [Installer](#installer) |
| créer le premier compte | [Premier démarrage](#premier-démarrage) |
| changer un réglage | [Changer un réglage](#changer-un-réglage) |
| mettre à jour ou revenir en arrière | [Mises à jour](#mises-à-jour) |
| sauvegarder ou restaurer | [Sauvegarde et restauration](#sauvegarde-et-restauration) |
| changer un mot de passe technique | [Secrets](#secrets) |
| comprendre une erreur | [Dépannage](#dépannage) |

## Prérequis

| Élément | Exigence |
|---|---|
| Système | Linux x86-64 |
| Docker | Engine **26** ou plus, plugin Compose **2.24.4** ou plus |
| Machine | 4 cœurs, 8 Go de mémoire, 30 Go de disque **plus** les médias |
| Réseau | port 8000 ouvert sur le réseau local ; ports SRT et RTMP si des flux arrivent du réseau |
| Stockages SMB / NFS | modules noyau `cifs` et `nfs` (Ubuntu : paquet `linux-modules-extra-$(uname -r)`) |
| Carte NVIDIA (facultative) | pilote installé : `nvidia-smi` doit répondre |

- Installer Docker : [documentation officielle](https://docs.docker.com/engine/install/), puis `sudo usermod -aG docker $USER` et se reconnecter.
- L'ingest MXL, activé par défaut, demande 10 Go libres et 20 à 40 min la première fois. S'il manque de la place, il est reporté. `--no-mxl` s'en passe.
- **Garder de la place sur le disque** : à 95 % de remplissage, la recherche passe en mode réduit.

## Installer

```bash
git clone https://github.com/Vadort/Theia.git /opt/mam && cd /opt/mam
scripts/install.sh --check        # vérifie les prérequis, ne modifie rien
scripts/install.sh                # installe et démarre
```

Le script pose ses questions ; **Entrée** garde la valeur proposée. Compter 10 à 20 min, plus l'image MXL.

**Ce qu'il fait** : vérifie le serveur, crée les secrets, propose les réglages, installe la prise en charge NVIDIA après accord, construit les images, démarre, puis
essaie vraiment l'interface et la carte graphique. Le résumé final donne toutes les adresses et le **code d'installation**.

**Ce qu'il ne fait pas** : installer Docker ou le pilote NVIDIA, ouvrir le pare-feu, créer des comptes, déclarer des stockages.

**Le relancer est sans risque** : secrets, choix, volumes et données sont conservés.

### Carte NVIDIA

| Situation | Résultat |
|---|---|
| pilote et outils Docker prêts | carte utilisée |
| pilote prêt, outils absents | le script installe `nvidia-container-toolkit` après accord, puis **redémarre Docker** |
| pas de carte, pilote en panne, ou `--no-gpu` | travail sur le processeur ; la transcription Whisper n'est pas disponible |

L'utilisation réelle est vérifiée par un essai d'encodage, d'analyse et de transcription ([media-processing.md](media-processing.md)).

## Premier démarrage

1. Ouvrir `http://IP_DU_SERVEUR:8000/`. La page de configuration demande le **code d'installation**, affiché par le script. Pour le revoir :
   `docker compose exec api python -m mam.cli setup-code`.
2. Créer le compte administrateur. Il n'existe aucun compte par défaut.
3. Créer les [comptes, groupes et droits](access-control.md), ou relier l'[annuaire AD / LDAP](access-control.md).
4. Créer l'arborescence des dossiers.
5. Déclarer les [stockages SMB / NFS](ingest.md#stockages-smbnfs), dont celui du playout.
6. Dans **Paramètres** : format pivot, [sauvegardes](#sauvegarde-et-restauration), notifications.

**À faire hors de Theia**

- Ouvrir au pare-feu le port 8000, et les ports SRT et RTMP s'ils servent. Ne jamais les exposer directement sur Internet : utiliser [HTTPS](deployment.md).
- Pour recevoir des flux SRT ou RTMP du réseau : `scripts/install.sh --ingest-bind 0.0.0.0`. Autres ports : `--ingest-ports MIN-MAX` (SRT), `--set INGEST_RTMP_PORT_MIN=…` et `INGEST_RTMP_PORT_MAX` (RTMP).
- Pour relier un logiciel de rédaction (MOS) : `scripts/install.sh --mos-bind 0.0.0.0`, puis Paramètres → Échanges.
- Sur le NAS, autoriser l'adresse du serveur et l'utilisateur **10001**.
- Copier le fichier `.env` en lieu sûr ([Secrets](#secrets)).

## Commandes utiles

À lancer depuis le dossier d'installation.

```bash
docker compose ps                              # état des services
docker compose logs -f api transcoder          # logs en direct
docker compose stop                            # arrêter (données gardées)
docker compose up -d                           # démarrer
curl -s http://127.0.0.1:8000/ready            # la base, Redis et les fichiers répondent-ils ?
docker ps --filter label=mam.ffmpeg-job        # traitements FFmpeg en cours
```

```bash
docker compose exec api python -m mam.cli reindex --repair      # réparer la recherche
docker compose exec api python -m mam.cli reindex               # la reconstruire
docker compose exec api python -m mam.cli reconcile             # relancer ce qui est bloqué
docker compose exec api python -m mam.cli create-user NOM --admin
```

⚠ **`docker compose down -v` efface toutes les données**, sans retour possible.

## Changer un réglage

**Ne pas éditer `.env`** : le script vérifie la valeur et redémarre ce qu'il faut.

```bash
scripts/install.sh                                              # revoir les réglages, question par question
scripts/install.sh --settings                                   # les afficher
scripts/install.sh --yes --no-build --audit-retention 180       # en changer un par son option
scripts/install.sh --yes --no-build --set PROXY_CRF=26          # ou par son nom
```

Toutes les variables : [configuration.md](configuration.md). `--set` refuse les secrets et les valeurs internes.

### Options les plus utiles

`scripts/install.sh --help` les donne toutes.

| Option | Défaut | Effet |
|---|---|---|
| `--yes` | — | aucune question |
| `--no-build`, `--no-start` | — | ne pas reconstruire ; ne pas démarrer |
| `--api-port`, `--api-bind` | 8000, `0.0.0.0` | port et adresse de l'interface |
| `--hardware` | — | affiche le matériel des serveurs et la configuration conseillée, sans rien changer |
| `--profile auto` | `standard` | applique la configuration conseillée, sans question ; `station` : réglages fixes d'un poste puissant (12 cœurs, 16 Go) |
| `--minio-dir`, `--minio-max-size` | demandés | disque des médias et place maximale |
| `--storage-root` | `/srv/mam/storages` | dossier des montages SMB / NFS |
| `--public-host` | détecté | adresse montrée aux émetteurs SRT et RTMP |
| `--grafana-user`, `--grafana-password-file` | `admin`, demandé | compte administrateur de Grafana |
| `--no-logs`, `--no-monitoring`, `--no-gpu`, `--no-mxl`, `--no-swagger` | tout activé | retirer un composant ; `--with-…` le remet |

**Capacité**

| Option | Défaut | Effet |
|---|---|---|
| `--ffmpeg-max` | 4 | traitements FFmpeg sur le processeur en même temps ; 24 au plus par serveur, places GPU comprises |
| `--ffmpeg-gpu-max` | 6 avec une carte | places en plus pour la carte NVIDIA, 10 au plus |
| `--ffmpeg-cpus`, `--ffmpeg-memory` | calculé, 768m | ressources de chaque traitement |
| `--api-workers`, `--api-memory` | 2, 1g | processus et mémoire de l'API |
| `--es-heap`, `--pg-memory`, `--minio-memory` | 512m, 512m, 1638m | mémoire de la recherche, de la base et des fichiers |

**Conservation et proxys**

| Option | Défaut | Effet |
|---|---|---|
| `--jobs-retention`, `--audit-retention`, `--logs-retention` | 30, 90, 7 jours | jobs terminés, journal d'audit, logs |
| `--metrics-retention` | 15d | mesures de Grafana |
| `--proxy-height` | 576 | hauteur des proxys |

**Swarm et HTTPS** (`--swarm`, `--worker`, `--https`…) : [deployment.md](deployment.md).

### Configuration conseillée selon le matériel

Le script lit les processeurs, la mémoire et la carte NVIDIA de ce serveur et de chaque worker (par SSH), puis affiche les
réglages en place à côté de ceux qu'il conseille pour chaque service : API, PostgreSQL, Elasticsearch, MinIO, indexation, workflows,
ingest, FFmpeg, supervision. Trois choix : **appliquer**, **modifier ligne par ligne**, **garder les valeurs en place**. À la relance,
Entrée garde les valeurs en place.

```bash
scripts/install.sh --hardware                                      # voir, sans rien changer
scripts/install.sh --worker mam@192.168.1.83 --hardware            # avec un worker
scripts/install.sh --yes --profile auto --minio-memory 3g          # appliquer ; une option donnée l'emporte
```

- **Un seul serveur** : la mémoire est partagée entre tous les services et FFmpeg.
- **Avec des workers** : la base, l'API et la supervision sont calculées sur le manager, FFmpeg sur le plus petit worker.
- **Places sur le processeur** : une pour 2 processeurs (fils). Beaucoup de places à 2 processeurs vident mieux la file que peu de
  grandes ; en échange, un gros fichier seul va moins vite.
- **Places sur la carte** : 6, ou 8 avec une carte de 8 Go, 12 processeurs et assez de mémoire.
- **Petite machine** : moins de traitements en même temps, et un avertissement si la mémoire ne suffit pas.

| Worker | Places processeur | Places carte | Mémoire par place |
|---|---|---|---|
| 4 cœurs, 12 Go, GTX 1050 Ti (mesuré) | 4 × 1 processeur | 6 | 950m |
| 6 cœurs / 12 fils, 16 Go, carte de 8 Go | 6 × 2 | 6 | 1050m |
| 6 cœurs / 12 fils, 32 Go, carte de 8 Go | 6 × 2 | 8 | 1800m |
| 12 cœurs / 24 fils, 32 Go, carte de 8 Go | 12 × 2 | 8 | 1250m |

Ce sont des valeurs de départ, tirées de nos tests de charge sur un worker 4 cœurs / 12 Go avec une GTX 1050 Ti ; pour les autres
machines, elles sont calculées et non mesurées.

Le script compare la mémoire demandée à celle de la machine et prévient en cas de dépassement.

## Fichiers et ports

| Fichier ou dossier | Contenu | Dans Git |
|---|---|---|
| `.env` | réglages et **secrets** | non |
| `secrets/` | mots de passe Grafana et Traefik, certificats | non |
| `docker-compose.override.yml` | ports publiés, créé par le script | non |
| `docker-compose*.yml` | la pile et ses parties facultatives | oui |
| `/srv/mam/storages` | montages SMB / NFS | — |
| `/srv/DB_PGSQL/BACKUP` | sauvegardes locales de la base | — |
| volumes `mam_pgdata`, `mam_miniodata` | la base et les médias : **ce qui compte** | — |

Le nom du projet Compose doit rester `mam`.

| Port | Service | Ouvert par défaut |
|---|---|---|
| 8000/tcp | interface et API | réseau local, sans chiffrement |
| 3000/tcp | Grafana | réseau local, avec mot de passe |
| 9000-9003/udp | SRT | ce serveur seulement |
| 1935-1938/tcp | RTMP | ce serveur seulement |
| 9001/tcp, 9090/tcp | console MinIO, Prometheus | ce serveur seulement |

Pour garder Grafana sur le serveur : `--consoles-bind 127.0.0.1`, puis `ssh -L 3000:127.0.0.1:3000 SERVEUR`.

## Ingest MXL

Bêta, activé par défaut. MXL partage des flux non compressés **en mémoire, sur le même serveur**. L'utilisation est décrite dans
[ingest.md](ingest.md) ; voici ce qui touche à l'installation.

- L'application de production écrit dans `/dev/shm/mxl` (autre dossier : `--mxl-domain CHEMIN`). Ses fichiers doivent être lisibles par l'utilisateur **10001**.
- Prévoir 4 à 8 cœurs pour enregistrer du Full HD 50p.
- Le dossier doit appartenir à `root` : sinon le système l'efface à la fin de la session de son propriétaire.

```bash
sudo chown root: /dev/shm/mxl && docker compose up -d --no-deps --force-recreate api ingest     # « supprimé sur l'hôte »
docker compose exec ingest gst-inspect-1.0 --exists mxlsrc && echo ok                           # l'image lit-elle MXL ?
```

Flux d'essai, sans application de production :

```bash
scripts/mxl-test-source.sh start --domain test      # vidéo 1080p25 et son, pendant 1 h
scripts/mxl-test-source.sh stop
```

## Mises à jour

Choisir un moment calme (page **Jobs**). Les jobs interrompus reprennent tout seuls.

```bash
cd /opt/mam
scripts/upgrade.sh --check              # nouveautés disponibles et état actuel ; ne change rien
scripts/upgrade.sh                      # sauvegarde, met à jour, puis teste (dépôt d'une courte vidéo, effacée ensuite)
scripts/upgrade.sh --test               # tester l'installation, à tout moment
scripts/upgrade.sh --rollback           # revenir à la version d'avant
```

<details>
<summary>Faire les mêmes étapes à la main</summary>

```bash
cd /opt/mam
scripts/backup.sh                       # 1. toujours sauvegarder d'abord
docker compose exec api alembic current # 2. noter la version de la base
git rev-parse --short HEAD              #    et celle du code
git pull                                # 3. nouvelle version
scripts/install.sh --yes                # 4. reconstruire et redémarrer
```

**Revenir en arrière**

1. Si la base a changé de version : `docker compose run --rm --no-deps api alembic downgrade VERSION_NOTÉE`, **avant** de changer de code.
2. `git checkout COMMIT_NOTÉ`, puis `scripts/install.sh --yes`.
3. Si le retour de la base est refusé, [restaurer la sauvegarde](#sauvegarde-et-restauration).

</details>

**Libérer de la place** après plusieurs mises à jour : `docker image prune`, puis `docker builder prune`.

<details>
<summary>Installation très ancienne : PostgreSQL 16 ou Redis 7.4</summary>

Le script s'arrête et le signale. Une seule fois :

```bash
scripts/backup.sh
docker compose down
scripts/upgrade-datastores.sh             # copie les anciens volumes, puis migre et vérifie
scripts/install.sh --yes
```

Retour : `docker compose down`, puis `scripts/upgrade-datastores.sh --rollback` et l'ancienne version du code.

Restes de l'ancienne pile Kibana : `scripts/elastic-logs-cleanup.sh` montre ce qui peut être supprimé, `--apply` le supprime.

</details>

## Sauvegarde et restauration

| À sauvegarder | Comment |
|---|---|
| **La base** | Paramètres → **Sauvegardes de la base** |
| **Les médias déposés** | `scripts/backup.sh --with-media`, ou les outils du disque |
| **`.env`** | le copier à part, dans un gestionnaire de mots de passe |
| Fichiers des stockages SMB / NFS | ceux du NAS |
| Recherche et files d'attente | inutile : elles se reconstruisent |

### Sauvegarder la base

Dans Paramètres → **Sauvegardes de la base** :

- **Quand** : à heure fixe (02:30 par défaut) ou toutes les 1 à 12 h, ou **Sauvegarder maintenant**. Un horaire manqué est rattrapé ; un échec est retenté 3 fois.
- **Copie locale**, active par défaut : `/srv/DB_PGSQL/BACKUP` sur le serveur de la base.
- **Copie ailleurs** : un stockage SMB / NFS en écriture, ou une destination SFTP, FTPS, FTP ou S3.
- **Combien** : les 14 dernières. Les sauvegardes lancées à la main restent jusqu'à leur suppression.

⚠ Une copie locale ne protège pas d'une panne du disque : **ajouter une destination ailleurs**.

La sauvegarde contient les comptes et les réglages, mais **ni les médias ni la clé `MAM_SECRET_KEY`**.

### Récupérer un fichier de sauvegarde

```bash
sudo ls -lh /srv/DB_PGSQL/BACKUP                                    # ce qui existe
F=$(sudo sh -c 'ls -t /srv/DB_PGSQL/BACKUP/*.dump | head -1')       # la plus récente
sudo install -o "$(id -un)" -m 600 "$F" ~/                          # la copier dans son dossier
scp 'UTILISATEUR@SERVEUR:theia-base-*.dump' .                       # depuis un autre poste
```

### Restaurer depuis l'interface

Paramètres → **Sauvegardes de la base** → **Restaurer** : choisir une sauvegarde de la liste, ou glisser un fichier `.dump`.

1. **Aperçu** : ce qu'elle contient, comparé à aujourd'hui. Rien n'est encore modifié.
2. **Confirmation** : mot de passe et mot « Restaurer ». L'échange prend 1 à 2 s, puis tout le monde se reconnecte.
3. **Retour possible** : l'ancienne base est gardée, avec **Revenir en arrière**. La supprimer une fois tout vérifié.

- Les workflows et envois qui étaient en cours dans la sauvegarde sont annulés, jamais rejoués.
- Les tokens d'API redeviennent ceux de la sauvegarde : révoquer à nouveau ceux qui l'ont été depuis.
- Une sauvegarde d'une version **plus récente** de Theia est refusée.

### Restaurer quand Theia ne démarre plus

```bash
scripts/restore.sh --list              # sauvegardes présentes
scripts/restore.sh --test FICHIER      # essai dans une base jetable, sans risque : à faire régulièrement
scripts/restore.sh FICHIER             # restaurer
docker compose exec api python -m mam.cli reindex
```

Un fichier abîmé ou une coupure ne change rien : la base actuelle n'est remplacée qu'à la toute fin, et elle est gardée à côté.

### Programmer aussi les médias

```cron
45 3 * * 0  cd /opt/mam && scripts/backup.sh --with-media                                >> ~/mam-backups/backup.log 2>&1
30 3 * * *  cd /opt/mam && docker compose exec -T api python -m mam.cli reindex --repair >> ~/mam-backups/reindex.log 2>&1
```

Copier ensuite `~/mam-backups` **hors du serveur**. Pour remettre les médias, services arrêtés (volume Docker par défaut) :

```bash
docker run --rm -v mam_miniodata:/data -v ~/mam-backups:/b alpine tar xzf /b/mam-media-DATE.tar.gz -C /data
```

## Secrets

Les secrets sont dans `.env` et `secrets/`, jamais dans Git, les logs ou une option de commande. Le script les crée au hasard.

<a id="cle-des-secrets"></a>

### La clé `MAM_SECRET_KEY`

Elle chiffre les mots de passe saisis dans l'interface et signe les adresses des webhooks. **La garder à part** : sans elle, une sauvegarde de la base ne permet pas de
relire ces mots de passe.

Si elle change, il faut :

- ressaisir les mots de passe de l'annuaire, des destinations, des hôtes d'API et des notifications ;
- redonner les nouvelles adresses de webhook aux systèmes externes.

### Changer un secret

| Secret | Marche à suivre |
|---|---|
| Grafana | `scripts/install.sh --reset-grafana-credentials` |
| Traefik (HTTPS) | `scripts/install.sh --reset-traefik-credentials` |
| `LAUNCHER_TOKEN`, `MOUNTER_TOKEN`, `MAM_SECRET_KEY` | changer dans `.env`, puis `docker compose up -d` |
| `S3_SECRET_KEY` | changer dans `.env`, puis `docker compose up -d` |
| `POSTGRES_PASSWORD` | `docker compose exec postgres psql -U mam -c "\password mam"`, puis `POSTGRES_PASSWORD` et `DATABASE_URL` dans `.env`, puis `docker compose up -d` |
| `ES_PASSWORD` | `docker compose exec elasticsearch bin/elasticsearch-reset-password -u elastic -i`, puis `.env` et `docker compose up -d` |

Mot de passe Grafana **perdu** : écrire le nouveau dans `secrets/grafana_admin_password`, puis

```bash
docker compose exec -T grafana grafana cli admin reset-admin-password --password-from-stdin < secrets/grafana_admin_password
```

En Swarm : [deployment.md](deployment.md#secrets).

## Dépannage

**Par où commencer** : `docker compose ps`, puis `docker compose logs --since 10m SERVICE`, puis le tableau « Theia — Logs » de Grafana.

### Démarrage

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| « l'api ne devient pas saine » | affichée par le script | suivre le remède indiqué ; sinon `docker compose logs api` |
| « password authentication failed » | `.env` et la base n'ont pas le même mot de passe | `scripts/pg-password.sh`, puis `docker compose up -d` |
| « LAUNCHER_TOKEN manquant » | `.env` incomplet | `scripts/install.sh` |
| `/ready` répond 503 | un service ne répond pas ; la réponse le nomme | `docker compose ps` |
| port 8000 déjà pris | autre logiciel | `scripts/install.sh --api-port 8080` |
| interface injoignable du réseau | pare-feu ou adresse d'écoute | ouvrir le port ; vérifier `--api-bind` |

### Traitements

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| jobs toujours « en attente » | toutes les places sont prises, ou lanceur en panne | page Jobs ; `docker compose logs ffmpeg-launcher` |
| échec « mémoire » ou code 137 | trop peu de mémoire par traitement | `--ffmpeg-memory`, ou `FFMPEG_CONTAINER_MEMORY_GPU` pour une transcription |
| Send to refusé « EBU R 103 » | image hors des niveaux permis | lire le rapport ; **Envoyer quand même** si la chaîne l'accepte |
| recherche réduite | Elasticsearch arrêté ou disque plein | libérer de la place, puis `reindex --repair` |
| pas de logs récents dans Grafana | Alloy ou Loki arrêté, ou disque plein | `docker compose logs alloy loki` |

### Stockages

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| identifiants refusés, serveur injoignable | compte, partage ou réseau | lire le message sur la carte ; **Tester** |
| dossiers qui ne répondent plus | montage figé | `docker compose restart storage-mounter` |
| « is not a shared mount » | réglage du système | `sudo mount --make-rshared POINT_DE_MONTAGE` |
| « droits d'écriture refusés », ou stockage absent des choix d'ingest | lecture seule, ou stockage de playout pour l'ingest | vérifier les « Droits constatés » ; autoriser l'utilisateur 10001 sur le NAS |

### Annuaire

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| « MAM_SECRET_KEY absente » | installation ancienne | `scripts/install.sh` |
| « secret illisible » | clé changée | ressaisir le mot de passe du compte de service |
| connexion refusée, nom introuvable | port, pare-feu ou DNS | ouvrir 636 ou 389 ; `getent hosts NOM` |
| certificat refusé | autorité interne inconnue, ou adresse IP au lieu du nom | coller le certificat de l'autorité ; utiliser le nom du certificat |
| connexion impossible (503) | annuaire injoignable | se connecter avec un compte local |
| synchronisation « avec des erreurs » | voir le détail par compte | corriger dans l'annuaire, ou le filtre |

### MXL

| Ce que l'on voit | Cause | Que faire |
|---|---|---|
| « non activé pour cette exécution » | moins de 10 Go libres | libérer de la place, relancer le script |
| « indisponible » | image sans MXL | relancer `scripts/install.sh` sans `--no-mxl` |
| aucun flux | pas d'application MXL ici, ou fichiers illisibles | vérifier le domaine et les droits de l'utilisateur 10001 |
| « supprimé sur l'hôte » | dossier effacé par le système | [Ingest MXL](#ingest-mxl) |

## Installer sans le script

```bash
cp .env.example .env && chmod 600 .env
# remplacer CHAQUE valeur change-me… par : openssl rand -hex 24
# DATABASE_URL=postgresql+psycopg://mam:MOT_DE_PASSE@postgres:5432/mam
# ajouter COMPOSE_PROJECT_NAME=mam, DOCKER_GID=$(stat -c %g /var/run/docker.sock), STORAGE_HOST_ROOT=/srv/mam/storages
sudo mkdir -p /srv/mam/storages
docker compose build && docker compose up -d
```

⚠ Sans le script, la console MinIO est ouverte sur le réseau (port 9001) : la restreindre dans `docker-compose.override.yml`.
