# Les services de Theia

[← Retour au README](../README.md)

Ce que fait chaque conteneur, avec qui il parle, et ce qui se passe s'il s'arrête. Le cycle de vie complet d'un média est dessiné dans le
[PDF](Theia-services-et-cycle-de-vie.pdf).

| Je veux… | Section |
|---|---|
| comprendre l'ensemble | [Vue d'ensemble](#vue-densemble) |
| suivre un média du dépôt à la lecture | [Parcours d'un média](#parcours-dun-média) |
| le détail d'un service | [Services de Theia](#services-de-theia), [Infrastructure](#infrastructure) |
| ouvrir un pare-feu | [Ports et liaisons](#ports-et-liaisons) |
| savoir ce qui casse si un service tombe | [Si un service s'arrête](#si-un-service-sarrête) |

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
  ffmpeg-launcher ──socket Docker──▶ conteneurs FFmpeg (un par job, 24 au plus par serveur, supprimés à la fin)
                                         └─ scripts « avec accès réseau » ──▶ script-proxy ──▶ Internet
  search-sync ── outbox PostgreSQL → file « search » ──▶ Elasticsearch
  workflow ──── étapes prêtes (PostgreSQL) ──▶ actions, travaux pour le transcoder, API externes, alertes
  ingest ◀───── SRT/UDP 9000-9003, RTMP/TCP 1935-1938 ; MXL (/dev/shm/mxl, même serveur) ──▶ file « index »
  mos-gateway ◀──▶ rédaction (MOS, 10540 et 10541) ; conduites dans PostgreSQL, affichées par l'api
  guardian ──── interroge l'API, relit les originaux ──▶ message aux administrateurs
  api, indexer ──LDAPS/StartTLS──▶ annuaire AD/LDAP (facultatif)
```

| Service | En une phrase | Combien |
|---|---|---|
| [`api`](#api) | l'interface, l'API et les droits | plusieurs possibles |
| [`indexer`](#indexer) | analyse les fichiers et parcourt les stockages | plusieurs possibles |
| [`transcoder`](#transcoder) | fait les vignettes, les proxys et les travaux média | un par nœud FFmpeg |
| [`ffmpeg-launcher`](#ffmpeg-launcher) | crée les conteneurs FFmpeg | un par serveur Docker |
| [`workflow`](#workflow) | fait avancer les workflows | plusieurs possibles |
| [`script-proxy`](#script-proxy) | filtre l'accès réseau des scripts | un |
| [`search-sync`](#search-sync) | tient l'index de recherche à jour | plusieurs possibles |
| [`ingest`](#ingest) | reçoit les directs SRT, RTMP et MXL | **un seul** |
| [`mos-gateway`](#mos-gateway) | échange les conduites avec la rédaction (MOS) | **un seul** |
| [`storage-mounter`](#storage-mounter) | monte les partages SMB / NFS | un par serveur |
| [`guardian`](#guardian) | surveille Theia et l'intégrité des originaux | un |
| [`db-backup`](#db-backup) | sauvegarde locale de la base (Swarm) | un |
| [`postgres`](#postgres) | la base : la vérité de Theia | un, plus une réplique |
| [`redis`](#redis) | les files d'attente et les verrous | un |
| [`minio`](#minio) | les fichiers | un |
| [`elasticsearch`](#elasticsearch) | la recherche | un |
| [`traefik`](#traefik) | l'entrée HTTPS (Swarm en production) | un |

**Quatre règles communes**

- **Rien d'important dans les conteneurs** : fichiers dans MinIO ou sur leur stockage d'origine, états dans PostgreSQL.
- **Une tâche peut être rejouée** sans créer de doublon. Un service arrêté en plein travail ne perd rien.
- **Le moins de droits possible** : utilisateur 10001 sans privilège, mémoire et processeur limités. Seule exception : `storage-mounter`.
- **Des logs en JSON**, sans aucun secret.

## Parcours d'un média

**Dépôt par l'interface**

1. **api** vérifie le droit de dépôt, range le fichier dans MinIO et crée le média.
2. **search-sync** l'ajoute à la recherche.
3. **indexer** lit sa durée, son format et ses pistes, puis demande la vignette et le proxy.
4. **transcoder** attend une place, puis **ffmpeg-launcher** crée un conteneur FFmpeg, supprimé à la fin. Le résultat va dans MinIO.
5. **api** affiche la vignette et lit le proxy, après contrôle des droits.

**Les autres entrées** rejoignent ce parcours :

- **Stockage SMB / NFS** : **storage-mounter** tient le montage, **indexer** repère le fichier et attend la fin de la copie. L'original reste sur place.
- **Direct SRT ou RTMP** : **ingest** enregistre, avec un proxy lisible pendant la réception, puis crée le média.
- **Subclip** : un média sans copie de l'original. Son proxy est découpé dans celui du média d'origine, attendu s'il n'est pas prêt.
  Proxy et vignette des subclips sont des tâches de fond : les médias déposés passent avant, une tâche sur cinq leur reste réservée.

**Les sorties**

- **Send to** : **transcoder** copie l'original dans un dossier temporaire du playout, contrôle, transcode au besoin, contrôle le résultat, puis le publie en le
  renommant.
- **Workflow** : **workflow** passe d'une brique à la suivante ; les briques qui touchent un fichier sont confiées au **transcoder**.

---

## Services de Theia

### api

**Le point d'entrée unique** : l'interface web, l'API et toutes les règles d'accès.

- Contrôle les droits **à chaque requête**, côté serveur.
- Sert les vignettes, proxys et originaux. Rien n'est lu directement dans MinIO.
- Cherche dans Elasticsearch, et dans PostgreSQL s'il ne répond pas.
- Applique les migrations de la base à son démarrage ; les autres services l'attendent.
- `/health` : le processus vit. `/ready` : la base, Redis et MinIO répondent aussi.

**Ne fait pas** : aucun traitement lourd, tout est confié aux workers.

### indexer

**Analyse les médias et découvre ceux des stockages.**

- Lit chaque fichier avec ffprobe : type réel, durée, dimensions, codecs. Un format non pris en charge est mis en échec sans bloquer la file.
- Parcourt les stockages : nouveau fichier, fichier modifié, fichier disparu. Un fichier absent est signalé, jamais supprimé.
- Lance les workflows « Média prêt ».
- Chaque minute, remet en file ce qui a été perdu en route (worker arrêté, panne).
- Chaque heure, supprime les anciens jobs terminés et le journal d'audit trop ancien ([durées](configuration.md#conservation)).
- Synchronise l'annuaire AD / LDAP si elle est activée.

**Ne fait pas** : il ne produit aucun fichier et ne modifie jamais une source. Il ignore les stockages de playout (`ply`) et ceux qui ne sont pas montés.

### transcoder

**Produit les fichiers et livre les envois.** Il organise le travail ; FFmpeg tourne dans des conteneurs à part.

- Vignettes, proxys, format pivot, formes d'onde ([media-processing.md](media-processing.md)).
- Travaux média des workflows, transferts SFTP, FTP, S3 et TAMS, lecture de texte (OCR).
- Envois **Send to**, watch folders des workflows, sauvegardes de la base vers un stockage ou une destination.

**Déroulement d'un job**

1. Attendre une place (24 au plus par serveur). La plus prioritaire passe d'abord, puis la plus ancienne ; les proxys et vignettes des médias déposés ont 30 min d'avance
   sur les briques.
2. Préparer un dossier de travail et y mettre la source, copiée une seule fois par nœud.
3. Demander l'exécution au lanceur et suivre la progression.
4. Vérifier le fichier, l'envoyer dans MinIO, enregistrer l'état, libérer la place.

**En cas de problème**

- Échec : le message de FFmpeg est gardé, avec **Relancer** dans la page Jobs.
- Déploiement : les travaux en cours sont rendus et repris aussitôt par le nouveau transcoder.
- Plantage : la place revient seule en 60 s et la tâche est reprise.
- Un job long n'a pas de durée maximale fixe : il est arrêté s'il n'avance plus.

**Ne fait pas** : il n'a pas accès à Docker. Il ne supprime un original que sur une action explicite d'un workflow, jamais sur un stockage en lecture seule.

### ffmpeg-launcher

**Le seul service autorisé à créer des conteneurs.** L'accès à Docker équivaut à un accès administrateur : il est isolé dans ce petit service plutôt que donné au
transcoder, qui manipule des fichiers non fiables.

- N'accepte que quelques outils (`ffmpeg`, bmx, `python3` pour la brique Script), avec des arguments et des chemins vérifiés.
- Refuse un job au-delà de sa limite, calculée selon le serveur.
- Vérifie par un essai réel si la carte NVIDIA est utilisable.
- Supprime toujours le conteneur à la fin, et les orphelins toutes les 30 s.

**Ne fait pas** : il ne connaît ni la base ni MinIO, et ne décide pas des jobs à lancer.

### Conteneurs de jobs FFmpeg

Un conteneur par traitement, puis il disparaît. Il est **sans réseau**, en lecture seule, sans privilège, et ne voit que le dossier de son job : un fichier piégé n'a
accès à rien d'autre.

```bash
docker ps --filter label=mam.ffmpeg-job        # sur le nœud FFmpeg, pendant un job
```

### workflow

**Fait avancer les [workflows](workflows.md)** de brique en brique, branches parallèles comprises.

- Lance les déclencheurs « Recherche enregistrée » et « Planifié ».
- Exécute chaque action avec les droits du propriétaire du workflow.
- Réessaie une erreur passagère, de plus en plus espacée ; une erreur définitive attend une relance.
- Envoie les [alertes](observability.md#alertes) aux administrateurs et prévient la personne dont un job a échoué.

**Ne fait pas** : aucun traitement de fichier.

### script-proxy

Seule sortie des scripts de workflow « avec accès réseau ». N'autorise que les hôtes déclarés, ou Internet selon la brique, jamais les services de Theia. Chaque
connexion est journalisée.

### search-sync

**Recopie les changements de PostgreSQL vers Elasticsearch.** Chaque changement est noté dans la base en même temps que la modification : aucun ne se perd, même si
Redis ou Elasticsearch sont arrêtés.

L'index peut être reconstruit à tout moment : [api.md](api.md).

### ingest

**Reçoit les directs [SRT, RTMP et MXL](ingest.md)** et les enregistre dans la médiathèque.

- SRT : enregistré tel quel, sans réencodage. Chiffrement obligatoire.
- RTMP : enregistré tel quel aussi. Clé de flux obligatoire, et chiffrement facultatif (RTMPS).
- MXL (bêta) : flux lus en mémoire partagée sur le même serveur, encodés en H.264. Compter 4 à 8 cœurs pour du Full HD 50p.
- S'arrête proprement à la durée maximale, à la taille maximale ou quand le disque se remplit.
- **N'utilise pas les places FFmpeg** : une file de transcodage saturée ne gêne pas l'enregistrement.

Une seule instance, car elle tient les ports d'écoute.

### mos-gateway

**Échange avec le logiciel de rédaction**, par le protocole MOS 2.8.

- Reçoit les conduites et chacun de leurs changements ; la page [Conduites](interface.md#conduites) les affiche.
- Annonce à la rédaction les médias des dossiers choisis, et l'état de chaque vidéo d'une conduite : prête ou non.
- Garde ses messages en base tant que la rédaction ne les a pas reçus : une coupure n'en perd aucun, et l'ordre est respecté.
- N'accepte que les adresses déclarées dans **Paramètres → Échanges**. MOS n'a ni chiffrement ni mot de passe : réseau interne seulement.

Une seule instance, car elle tient les ports d'écoute. Sans rédaction déclarée, elle ne fait rien.

**Essayer sans rédaction** : `python scripts/simulators/nrcs.py --theia <adresse du serveur> --changes 20` joue une rédaction complète.

### storage-mounter

**Monte les partages SMB et NFS** déclarés dans le menu Stockage et surveille leur état.

- En **lecture seule** par défaut. Un partage qui ne répond plus ne bloque pas le reste.
- Mesure les vrais droits d'accès et l'espace libre, et donne une erreur compréhensible.
- Garde les mots de passe SMB dans son volume privé : jamais en base, ni dans les logs.

C'est le seul service privilégié, car monter un partage l'exige. Il ne lit ni ne supprime aucun fichier.

### guardian

- **Guetteur** : interroge l'API toutes les 30 s. Après 5 min sans réponse, il prévient les administrateurs, puis une fois au retour. Il est sur le worker en Swarm :
  il prévient même si le manager est éteint.
- **Intégrité** : relit lentement chaque original et compare son empreinte. Il signale, mais ne répare ni ne copie rien.

Réglages et détails : [observability.md](observability.md).

### db-backup

En Swarm : sauvegarde locale programmée dans `/srv/DB_PGSQL/BACKUP`, et restauration demandée dans l'interface. En Compose, le transcoder s'en charge.
Voir [installation.md](installation.md#sauvegarde-et-restauration).

---

## Infrastructure

### postgres

**La vérité de Theia** : comptes, droits, dossiers, médias, métadonnées, jobs, workflows, journal d'audit. PostgreSQL 18, volume `mam_pgdata`.

C'est la donnée la plus précieuse : [la sauvegarder](installation.md#sauvegarde-et-restauration).

### postgres-replica

En Swarm avec un worker : une seconde base qui recopie la première en continu.

- PostgreSQL en panne : elle prend le relais **toute seule**.
- Machine du manager perdue : quelqu'un doit décider de la promouvoir ([marche à suivre](deployment.md#promouvoir-la-réplique-à-la-main)).
- **Ce n'est pas une sauvegarde** : une suppression par erreur y est recopiée aussitôt.

### redis

**La coordination** : files d'attente, places FFmpeg, verrous, cache des droits. Le service s'appelle `redis`, l'image est **Valkey 9**, qui parle le même
protocole.

Aucune sauvegarde nécessaire : si tout est perdu, Theia remet en file ce qui était en cours.

### minio

**Les fichiers**, par le protocole S3 : originaux déposés ou reçus, vignettes, proxys, pivots, fichiers des workflows. Les médias d'un stockage SMB / NFS restent
sur leur stockage.

Jamais public. Volume `mam_miniodata`, ou un disque à part (`MINIO_DATA_DIR`).

### elasticsearch

**La recherche** des médias (les logs sont dans Loki). Reconstructible depuis PostgreSQL : aucune sauvegarde.

⚠ À 95 % de disque plein, il passe en lecture seule : la recherche continue alors dans PostgreSQL.

### traefik

En Swarm de production : l'entrée HTTPS. Redirige HTTP vers HTTPS, porte le certificat et répartit les requêtes entre les API
([deployment.md](deployment.md#production-en-https)). Il relit auprès de l'API, toutes les 5 s, le réglage qui
[active ou désactive HTTPS](deployment.md#activer-ou-désactiver-https).

### Logs et supervision

Facultatifs ; les logs sont installés par défaut. Utilisation : [observability.md](observability.md).

| Service | Rôle |
|---|---|
| Alloy, Loki | collecter et garder les logs |
| Prometheus, Alertmanager | mesures et alertes |
| Grafana | 13 tableaux de bord, logs et traces (port 3000) |
| Jaeger | traces des demandes |
| cAdvisor, node-exporter, exporters | mesures des conteneurs, des serveurs et des dépendances |
| `observability-setup` | crée les comptes de lecture, puis s'arrête |

Les services d'essai `samba-test`, `nfs-test` et `mxl-demo-generator` ne démarrent jamais en production.

---

## Si un service s'arrête

Docker les relance tout seuls. En attendant :

| Service arrêté | Effet |
|---|---|
| `api` | interface et API indisponibles ; les traitements en cours continuent |
| `indexer` | les nouveaux médias attendent leur analyse |
| `transcoder`, `ffmpeg-launcher` | jobs en attente, jamais en échec pour cette raison |
| `workflow` | les workflows s'arrêtent à la brique en cours, puis reprennent |
| `search-sync` | les derniers changements manquent dans la recherche, puis arrivent |
| `mos-gateway` | les conduites ne bougent plus ; tout est rattrapé au retour |
| `ingest` | enregistrements interrompus ; l'interface le signale |
| `storage-mounter` | les montages restent ; pas de nouveau stockage |
| `elasticsearch` | la recherche passe par PostgreSQL |
| `redis` | plus de connexion ni de nouvelle tâche ; tout est remis en file au retour |
| `minio` | plus de lecture ni de dépôt |
| `postgres` | tout s'arrête, sauf si la réplique prend le relais |

Ces pannes ont été essayées pour de vrai : [scripts/pannes/RESULTS.md](../scripts/pannes/RESULTS.md).

---

## Ports et liaisons

**Ports ouverts vers l'extérieur**

| Port | Service | Pour |
|---|---|---|
| 8000/tcp | `api` | interface et API (Compose) |
| 80, 443/tcp | `traefik` | interface et API en HTTPS (Swarm) ; 80 : renvoi vers HTTPS, ou accès direct si HTTPS est désactivé |
| 3000/tcp | Grafana | supervision (Swarm : par `traefik`) |
| 9000-9003/udp | `ingest` | flux SRT |
| 1935-1938/tcp | `ingest` | flux RTMP et RTMPS |
| 10540, 10541/tcp | `mos-gateway` | conduites MOS (Compose : en local par défaut) |
| 9001/tcp | `minio` | console, en local seulement |

**Sorties de Theia**

| De | Vers | Protocole |
|---|---|---|
| `storage-mounter` | NAS | SMB 445, NFS 2049 |
| `api`, `indexer` | annuaire | LDAPS 636 ou StartTLS 389 |
| `api` | fournisseur d'identité (OpenID Connect) | HTTPS |
| `transcoder` | destinations | SFTP, FTP(S), S3, HTTP(S) pour TAMS |
| `workflow`, `guardian` | courriel, Matrix, API déclarées | SMTP, HTTP(S) |
| `mos-gateway` | rédaction | MOS 10540 et 10541 |
| `script-proxy` | hôtes autorisés | HTTP(S) |

Les mots de passe de ces liaisons sont chiffrés par `MAM_SECRET_KEY`.

**À l'intérieur** (jamais publié)

| De | Vers | Port | Protection |
|---|---|---|---|
| `api` | `storage-mounter` | 8091 | `MOUNTER_TOKEN` |
| `transcoder` | `ffmpeg-launcher` | 8090, ou socket local en Swarm | `LAUNCHER_TOKEN` |
| `guardian` | `api` | 8000 | — |
| `ffmpeg-launcher` | Docker | socket | seul service de Theia à pouvoir créer des conteneurs |
| `workflow` | Alertmanager | 9093 | — |
| tous | PostgreSQL 5432, Redis 6379 | | mot de passe |
| `api`, workers, `ingest`, `guardian` | MinIO | 9000 | clés S3 |
| `api`, `search-sync` | Elasticsearch | 9200 | mot de passe |
| Prometheus | services de Theia | 9100 | — |
| services | Alloy (traces) | 4318 | — |

**Files d'attente dans Redis**

| File | Remplie par | Lue par |
|---|---|---|
| `index` | `api`, `ingest`, `indexer`, `workflow`, `transcoder` | `indexer` |
| `derive` | `indexer`, `api`, `workflow`, `transcoder` | `transcoder` |
| `derive-live` (prioritaire) | `ingest` | `transcoder` |
| `search` | `search-sync` | `search-sync` |

Les travaux des workflows et les envois Send to attendent dans PostgreSQL, triés par priorité.

<details>
<summary>Principales clés Redis, pour le dépannage</summary>

| Clé | Contenu |
|---|---|
| `mam:q:*`, `mam:dedup:*` | files, anti-doublon |
| `mam:ffmpeg:slots` | places FFmpeg prises |
| `mam:lock:*`, `mam:ldap:sync:*`, `mam:retention:lock` | verrous |
| `mam:rights:{compte}` | cache des droits |
| `mam:media:*`, `mam:login:*` | jetons de lecture, échecs de connexion |
| `mam:*:heartbeat`, `mam:worker:*` | services vivants |
| `mam:accel`, `mam:accel:refresh` | état du GPU, nouvel essai demandé |
| `mam:alerts`, `mam:db-restore` | alertes envoyées, restauration en cours |

</details>

Régénérer le PDF : voir [development.md](development.md#régénérer-le-pdf).
