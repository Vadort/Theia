# Développement

[← Retour au README](../README.md)

Arborescence du dépôt, tests, vérification de bout en bout et décisions techniques.
Contribuer : [CONTRIBUTING.md](../CONTRIBUTING.md).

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
  pivot.py           # format pivot : profils (MXF XDCAM HD422 recommandé, DNxHR, ProRes ; aucun par défaut), réglage, demande
  storages/          # stockages SMB/NFS : validation et montage (spec, mounter), fichiers en place (files), scans (scanner)
migrations/          # Alembic
tests/               # pytest
deploy/swarm/        # piles Docker Swarm (commune, logs, supervision, local, prod), storage-mounter du nœud média
deploy/monitoring/   # Prometheus, Alertmanager, Grafana (tableaux générés), Jaeger, règles d'alerte
deploy/logs/         # Loki (stockage, rétention), Grafana Alloy (collecte des logs des conteneurs)
scripts/swarm.sh     # exploitation Swarm : build, secrets, deploy, jobs, verify, backup
Dockerfile, docker-compose*.yml (développement), alembic.ini, pyproject.toml, .env.example
```

## Tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
```

Les tests de migration (`tests/test_migrations.py`) nécessitent un PostgreSQL jetable ; ils sont ignorés sans `TEST_DATABASE_URL` :

```bash
docker run -d --rm --name mam-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=mam_test -p 55432:5432 postgres:18-alpine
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
3. la persistance de Valkey (files de tâches) après un redémarrage ;
4. le rendu des piles Docker Swarm (`docker stack config`), si `deploy/swarm/mam.env` existe.

Il s'arrête au premier échec et indique le service à inspecter.

## Décisions provisoires

- Stockage S3 : MinIO, épinglé par digest. L'image `minio/minio` a été retirée de Docker Hub et de quay.io (constaté le 2026-11-25) ; le dépôt utilise `cgr.dev/chainguard/minio` (non root, uid 65532), dont seul le tag `latest` est gratuit, d'où l'épinglage par digest. Mettre à jour : `docker pull cgr.dev/chainguard/minio:latest` puis reporter le nouveau digest dans `docker-compose.yml` et `deploy/swarm/stack.yml`. À moyen terme, envisager une alternative S3 maintenue en libre (MinIO communautaire n'est plus distribué en image).
- File de tâches (`mam/queue.py`) : listes Redis, sans Celery/RQ. Une tâche = (type, asset) ; un verrou Redis empêche de la mettre deux fois en file. Une tâche prise passe dans une liste « en cours » et n'en sort qu'à la confirmation. En cas d'échec, elle est remise en file jusqu'à `TASK_MAX_RETRIES`, puis placée dans `mam:q:{file}:failed` avec l'erreur (consultable via `failed()` / `stats()`). Une tâche dont le worker s'arrête est reprise après `TASK_VISIBILITY_TIMEOUT` : une tâche peut donc s'exécuter deux fois, les traitements doivent être idempotents.
  - Les opérations sur plusieurs clés (mise en file avec verrou, confirmation, échec) sont des scripts Lua atomiques : un crash ne peut pas laisser un verrou sans tâche. La liste des échecs garde les 1000 dernières entrées.
  - Persistance : Redis en AOF (`appendfsync everysec`, donc jusqu'à environ 1 s de tâches perdues lors d'un crash), volume dédié, `maxmemory` sans éviction (Redis refuse les écritures plutôt que de supprimer des tâches).
  - Rattrapage depuis PostgreSQL (`mam/reconcile.py`, toutes les `RECONCILE_INTERVAL_SECONDS` dans l'indexer, ou `python -m mam.cli reconcile`) : remet en file les assets et dérivés `pending`/`processing` plus anciens que `RECONCILE_STALE_SECONDS`, ainsi que les dérivés attendus jamais créés. L'anti-doublon empêche toute duplication. Les éléments `failed` ne sont jamais relancés automatiquement.
- PostgreSQL, MinIO et Redis : mise à jour `stop-first` en Swarm, jamais deux conteneurs sur le même volume.
- Droits sur les outils et les actions (migration 0030) : liste **fixe en code** (`mam/capabilities.py`) plutôt que des rôles configurables en base : chaque droit correspond à un contrôle précis dans l'API, un droit inventé en base ne protégerait rien. Attribution directe et par groupe (union), comme les accès aux dossiers. Les actions sur les médias s'**ajoutent** au droit du dossier (jamais l'un sans l'autre) pour ne pas créer un second chemin d'accès aux médias. Reprise de l'existant par la migration (droits par défaut explicites pour chaque compte, plutôt qu'un « tout autorisé si aucune ligne » implicite) et hook `after_insert` sur `User` pour tous les chemins de création. Garde-fous contre l'élévation de privilège centralisés dans `mam/api/capability_routes.py`.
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
