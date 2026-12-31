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
  api/ui_files.py    # sert l'interface sous /ui/v/<empreinte>/, gardée par le navigateur jusqu'à la version suivante
  auth.py            # mots de passe, sessions, limitation des tentatives
  api/auth_routes.py # routes /auth et /users
  cli.py             # commandes d'administration (create-user)
  ingest/connectors.py # interface commune des connecteurs d'ingest et registre
  ingest/srt.py      # connecteur SRT (écoute, chiffrement, diagnostic)
  ingest/rtmp.py     # connecteur RTMP ; récepteur : ingest/rtmp_server.py
  ingest/recorder.py # service ingest : réception, enregistrement, finalisation sans doublon
  pivot.py           # format pivot
  workflows/         # moteur de workflows : graphe, briques, travaux média
  subclips.py        # subclips et leurs médias enfants
  projects.py        # projets de montage
  storages/          # stockages SMB/NFS : validation et montage (spec, mounter), fichiers en place (files), scans (scanner)
  api/ingest_agent_routes.py # postes d'ingest : annonces, coupure, journal
  integrations/      # panneaux Adobe et installeurs de l'agent d'ingest, servis par l'API
migrations/          # Alembic
ingest-agent/        # agent d'ingest des postes (cartes caméra) : code, tests et installeurs à part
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

- Python **3.12**. Avec uv : `uv run --python 3.12 --extra dev pytest`.
- Les tests `test_real_*` utilisent le FFmpeg de la machine, qui doit inclure **libx264** (Fedora : paquet `ffmpeg` de RPM Fusion).
- Les tests de l'interface demandent Node : `node --test tests/ui/*.test.mjs`.
- Les tests de recherche réelle demandent `TEST_ES_URL`, ceux de migration un PostgreSQL jetable :

```bash
docker run -d --rm --name mam-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=mam_test -p 55432:5432 postgres:18-alpine
TEST_DATABASE_URL=postgresql+psycopg://postgres:test@localhost:55432/mam_test pytest
```

Le dépôt n'a pas d'intégration continue : lancer les tests avant de proposer un changement. Seul workflow GitHub, lancé à la main : la construction des
[installeurs de l'agent d'ingest](../ingest-agent/docs/installation.md#construire-les-installeurs). Tests de l'agent : `cd ingest-agent && python -m unittest`.

### Tests de charge

Sur le manager, contre la pile en service. Les données de test sont isolées, puis supprimées ; les options sont en tête du script.

```bash
scripts/loadtest/swarm.sh --confirm-swarm mam --users 50 --workflows 8 --features 300      # charge et tour des fonctions
scripts/loadtest/swarm.sh --confirm-swarm mam --features 60 --feature-cases "archivage"    # un seul contrôle
```

Résultats : `scripts/loadtest/RESULTS-*.md`. Pile Compose jetable : `scripts/loadtest/run.sh`.

## Vérification de bout en bout

```bash
cp .env.example .env            # puis changer les mots de passe
scripts/verify_stack.sh
```

Le script essaie les migrations sur une base jetable, démarre la pile, dépose une vidéo et attend sa vignette et son proxy, redémarre Valkey, puis vérifie les fichiers
Swarm. Il s'arrête au premier échec et nomme le service à regarder.

## Traduire l'interface

Le français est la langue de référence ; l'anglais est dans `mam/ui/static/js/locales/en.js`.

```bash
python3 scripts/i18n_extract.py --missing             # textes sans traduction
python3 scripts/i18n_extract.py --add FICHIER.tsv     # les ajouter
```

## Régénérer le PDF

Trois PDF dans `docs/`, chacun fait depuis la page du même nom dans `docs/src/`. Exemple :

```bash
uv run --no-project --python 3.12 --with playwright python docs/src/build_pdf.py \
  "$PWD/docs/src/Theia-services-et-cycle-de-vie.html" "$PWD/docs/Theia-services-et-cycle-de-vie.pdf"
```

## Règles à connaître avant de modifier

**Files de tâches** (`mam/queue.py`)

- Une tâche peut s'exécuter **deux fois** : tout traitement doit pouvoir être rejoué sans doublon.
- Un verrou évite de mettre deux fois la même tâche en file. Après `TASK_MAX_RETRIES` échecs, elle va dans `mam:q:{file}:failed`.
- `mam/reconcile.py` remet en file ce qui a été perdu, d'après PostgreSQL. Il ne relance jamais un élément `failed`.
- Une erreur passagère (réseau, stockage, base) se retente ; une erreur du fichier échoue tout de suite, pour ne pas bloquer la file.

**Recherche**

- Toute écriture d'un média par l'ORM ajoute une ligne `search_outbox` dans la même transaction (hook `before_flush` de `mam/models.py`).
- Un `UPDATE` ou `DELETE` SQL direct contourne ce hook : il doit ajouter la ligne lui-même.

**Proxys**

- Toujours H.264 dans un MP4, quel que soit le format pivot.
- Un proxy n'est déclaré prêt qu'après vérification qu'un navigateur peut vraiment le lire.
- Sa clé est fixe (`derivatives/{asset_id}/proxy.mp4`) : le refaire remplace l'ancien.

**Droits**

- Ils sont contrôlés dans l'API, jamais seulement dans l'interface.
- Les droits sur les outils sont une liste **fixe en code** (`mam/capabilities.py`) : chacun correspond à un contrôle précis.
- Une action sur un média demande le droit de l'action **et** celui du dossier.

**Identifiants** : l'UUID est la clé réelle. L'ID court de 6 caractères est tiré au hasard et ne sert qu'aux personnes.

**Base** : les migrations sont appliquées au démarrage de l'API ; en Swarm, `scripts/swarm.sh migrate` les applique avant la mise à jour.

**MinIO** : l'image vient de Chainguard et elle est fixée par son empreinte, car MinIO ne publie plus d'image. Pour la mettre à jour, reporter la nouvelle empreinte dans
`docker-compose.yml` et `deploy/swarm/stack.yml`.
