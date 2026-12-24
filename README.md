<div align="center">

# Theia

**Media Asset Management open source pour la télévision et la production audiovisuelle**

Importer, indexer, rechercher, prévisualiser et diffuser vos médias, avec des droits par dossier
et des traitements FFmpeg isolés.

[![Licence Apache 2.0](https://img.shields.io/badge/licence-Apache%202.0-blue.svg)](LICENSE)
[![Tests](https://github.com/Vadort/Theia/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Vadort/Theia/actions/workflows/tests.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL 18](https://img.shields.io/badge/PostgreSQL-18-4169E1?logo=postgresql&logoColor=white)
![Valkey 9](https://img.shields.io/badge/Valkey-9-6983FF?logo=valkey&logoColor=white)
![Elasticsearch 8.19](https://img.shields.io/badge/Elasticsearch-8.19-005571?logo=elasticsearch&logoColor=white)
![Traefik 3](https://img.shields.io/badge/Traefik-3-24A1C1?logo=traefikproxy&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose%20%7C%20Swarm-2496ED?logo=docker&logoColor=white)

[Fonctionnalités](#fonctionnalités) · [Démarrage rapide](#démarrage-rapide) · [Architecture](#architecture) ·
[Documentation](#documentation) · [Contribuer](#contribuer)

</div>

> **In English** — Theia is an open source Media Asset Management system for broadcast and video production: ingest
> (upload, SRT, SMB/NFS), search, H.264 proxies, per-folder permissions, and a visual workflow engine (transcoding, QC,
> transcription, delivery). It runs on Docker Compose or Docker Swarm. The web interface is available in English and
> French; the documentation is in French. Issues and pull requests in English are welcome.

> **État du projet** : version 0.x, en développement actif. Sauvegardez avant chaque mise à jour.

---

## Fonctionnalités

| | |
|---|---|
| **Médiathèque** | Import par l'interface ou l'API, liste ou mosaïque, aperçu sans quitter la liste, fiche média avec lecteur et timecode SMPTE, versions de l'original, métadonnées descriptives et personnalisées (clé/valeur). |
| **ID des assets** | Chaque média reçoit un ID court unique de 6 caractères (`K8M3QZ`), affiché partout et recherchable, en entier ou en partie (`K8M`, `M3QZ`). |
| **Recherche rapide** | Elasticsearch avec analyse française : début de mot, plusieurs mots, casse et accents indifférents, filtres, tri, pagination. Bascule automatique sur PostgreSQL si Elasticsearch est indisponible. |
| **Dossiers et droits** | Explorateur avec glisser-déposer. Accès par dossier, **Interdit**, **Lecture seule**, **Dépôt**, **Modification** et **Gestion du dossier**, pour une personne ou un **groupe**, hérités par les sous-dossiers avec exceptions. Contrôle côté API ; droits calculés une fois puis gardés en cache (Valkey), invalidés dès qu'un dossier, un droit, un groupe ou un compte change. |
| **Traitements** | Analyse ffprobe, vignettes JPEG, proxys **H.264/MP4** lisibles dans le navigateur (y compris pendant leur création), format pivot configurable (aucun par défaut, MXF recommandé), accélération **NVENC** si un GPU NVIDIA est utilisable. |
| **Jobs isolés** | Chaque transcodage tourne dans un conteneur FFmpeg dédié, limité en CPU et mémoire, supprimé à la fin. **12 au plus** en même temps, limite appliquée de façon centrale. Relance d'un job en échec depuis la page Jobs ou la fiche. |
| **Ingest** | Réception de flux **SRT**, sources **MXL** (bêta), stockages **SMB/NFS** indexés en place et surveillés comme des watch folders, sans doublon. |
| **Send to** | Envoi vers le playout au format pivot, avec rapport de conformité. |
| **Workflows** | Automatismes en **briques posées sur un canevas** et reliées par des liens courbes (branches parallèles, conditions, boucles « pour chaque », sous-workflows). **Déclencheurs** : média prêt, recherche enregistrée, planifié, lancement manuel, **webhook** (adresse signée propre au workflow), **watch folder** SMB/NFS (indépendant de l'indexation du stockage), appelé par un autre workflow. **Briques** : métadonnées (lire, écrire, attendre, sidecar), renommer, déplacer, supprimer ; transcoder, contrôle qualité, rewrap, timecode, conversion, incrustation, slate, sonie, sous-titres, transcription Whisper (GPU), **pistes audio**, **texte à l'image (OCR, Tesseract)**, détection de défauts, PSE, conformité, empreinte — tous les traitements sur le **worker** ; créer un asset, copies, dépôt sur un stockage, Send to, **livrer en SFTP / FTP / S3**, **envoyer vers TAMS et importer depuis TAMS**, **archiver / restaurer** l'original ; appel d'API, script Python isolé, notification (e-mail, Matrix), validation par une personne, attente d'un événement, rapport, marqueurs. **Variables globales** `{const.*}` (Paramètres). Jobs visibles en direct sur le canevas ; droits du propriétaire revérifiés à chaque étape, relance d'une étape en échec. |
| **TAMS** | API ouverte [TAMS](https://github.com/bbc/tams) 8.2 (BBC) **en lecture seule**, à activer dans Paramètres : originaux, proxys et directs SRT lisibles par les logiciels compatibles, sans copie, avec les droits de Theia ([détails](docs/api.md#tams)). Échanges avec un autre serveur TAMS par les workflows, sans réencodage. |
| **Subclips** | Extraits virtuels IN/OUT d'une vidéo. Chacun est aussi un média, avec sa fiche, son ID, son proxy et ses métadonnées, sans copie de l'original ; un Send to du subclip livre le segment en fichier physique. |
| **Transcription** | Texte minuté sur la fiche : cliquer une phrase va à ce moment ; cherchable dans Médias. |
| **Projets de montage** | Projets Premiere Pro, After Effects et DaVinci Resolve (LUT comprises), avec versions, dossier complet et arborescence rendus en ZIP ([détails](docs/ingest.md#projets-de-montage)). |
| **Sécurité** | **HTTPS** par Traefik en production Swarm (certificat fourni ou auto-signé), sessions révocables (12 h au plus, 1 h d'inactivité), tokens d'API à droits limités, annuaire **AD/LDAP**, audit des actions sensibles, médias servis uniquement par l'API après contrôle des droits. Aucun compte par défaut. |
| **Performances** | Droits par dossier en cache (Valkey), arborescence avec ETag (réponse 304 sans relecture), réponses compressées en gzip. Testé 3 h avec 200 utilisateurs simultanés et 25 workflows en parallèle, sur un cluster de deux nœuds : 95 % des requêtes en moins de 63 ms, 0,11 % d'erreurs ([test de charge](scripts/loadtest/RESULTS-workflows-3h.md), [mesures](scripts/bench/RESULTS.md)). |
| **Observabilité** | Logs JSON dans **Loki**, métriques **Prometheus**, traces **Jaeger**, tableaux de bord et alertes **Grafana** fournis. |

## Démarrage rapide

**Prérequis** : Linux x86-64, Docker Engine ≥ 26, Docker Compose v2 ≥ 2.24.4.

### Sur un serveur (recommandé)

```bash
git clone https://github.com/Vadort/Theia.git /opt/mam && cd /opt/mam
scripts/install.sh --check     # vérifie les prérequis, ne modifie rien
scripts/install.sh             # installe et démarre la pile complète (propose les réglages au lancement)
scripts/install.sh --settings  # réglages actuels ; les changer : --set CLÉ=VALEUR, --audit-retention 180…
```

Ouvrez ensuite `http://IP_DU_SERVEUR:8000/`. Au premier démarrage, une page de configuration permet de créer le
compte administrateur. Elle se ferme dès qu'un administrateur existe.

Le script génère les secrets, construit les images et propose les réglages de capacité. Options, configuration,
sauvegardes et dépannage : **[guide d'installation](docs/installation.md)**.

### En local, pour développer

```bash
cp .env.example .env           # puis remplacer les mots de passe
docker compose up --build
```

| Adresse | Contenu |
|---|---|
| http://localhost:8000/ | interface web |
| http://localhost:8000/docs | documentation interactive de l'API (Swagger UI) |
| http://localhost:9001/ | console MinIO |

### Sur un cluster Docker Swarm

```bash
sudo -E scripts/install.sh --swarm                          # un seul serveur
sudo -E scripts/install.sh --swarm --worker mam@IP_WORKER   # API et données ici, FFmpeg et ingest sur le worker
sudo -E scripts/install.sh --swarm --worker mam@IP_W1 --worker mam@IP_W2   # FFmpeg réparti sur deux workers
```

Avec des workers, chaque conteneur FFmpeg est créé sur un worker (12 au plus pour tout le cluster), l'ingest SRT tourne
sur le premier, et un stockage SMB/NFS ajouté dans l'interface est monté sur tous les nœuds. Prérequis : accès SSH par
clé aux workers, ports 2377/tcp, 7946/tcp+udp et 4789/udp ouverts entre les nœuds. Testé sur un cluster de deux nœuds (un manager, un worker avec GPU). Voir le
**[guide Swarm](docs/deployment.md)**.

## Architecture

```
                    navigateur / clients API
                              │  HTTP :8000
                              ▼
   ┌──────────────────────── api ─────────────────────────┐
   │ interface web · API REST · droits · sessions         │
   └───┬────────────┬─────────────┬───────────────┬───────┘
       │            │             │               │
  PostgreSQL      Valkey        MinIO       Elasticsearch
   (vérité)    (files, verrous) (fichiers)   (recherche)
       ▲            ▲             ▲               ▲
       │            │             │               │
   indexer ─── ffprobe, scans des stockages ──────┤
   transcoder ── ffmpeg-launcher ── conteneurs FFmpeg (12 au plus)
   search-sync ── PostgreSQL → Elasticsearch ─────┘
   ingest ◀── flux SRT / MXL        storage-mounter ──▶ NAS SMB/NFS
```

- **PostgreSQL** est la source de vérité. **Elasticsearch** n'est qu'un index, reconstructible à tout moment.
- Les workers ne gardent aucun état local durable. Les fichiers vont dans le stockage objet S3 (MinIO), les états
  dans PostgreSQL.
- Les tâches passent par des **files Valkey** (protocole Redis), avec un nombre de tentatives limité, une protection anti-doublon et
  la reprise des tâches abandonnées.

Rôle détaillé de chaque service : **[docs/services.md](docs/services.md)**.

## Documentation

| Guide | Contenu |
|---|---|
| [Installation et exploitation](docs/installation.md) | prérequis, `install.sh`, premier démarrage, mises à jour, sauvegardes, secrets, dépannage |
| [Configuration](docs/configuration.md) | variables d'environnement, lancement local, redémarrage du serveur, performances |
| [Services](docs/services.md) | rôle de chaque conteneur, échanges entre services, parcours d'un média |
| [API, recherche et métadonnées](docs/api.md) | import, recherche, ID des assets, métadonnées descriptives, index Elasticsearch |
| [Interface web](docs/interface.md) | écrans, parcours, raccourcis clavier, accessibilité |
| [Utilisateurs et droits](docs/access-control.md) | comptes, sessions, droits par dossier, AD/LDAP, groupes, audit, tokens d'API |
| [Traitement des médias](docs/media-processing.md) | jobs FFmpeg en conteneurs, proxys H.264, NVENC, format pivot |
| [Ingest, stockages et envois](docs/ingest.md) | SRT, MXL, stockages SMB/NFS, watch folders, Send to |
| [Workflows](docs/workflows.md) | canevas, briques, déclencheurs, jobs, droits, fiabilité |
| [Logs et supervision](docs/observability.md) | Loki, Grafana, Prometheus, Jaeger, alertes |
| [Déploiement Docker Swarm](docs/deployment.md) | cluster, secrets, mises à jour, sauvegarde, comparaison Swarm / Nomad |
| [Développement](docs/development.md) | arborescence, tests, vérification de bout en bout, décisions techniques |
| [Mesures de performance](scripts/bench/RESULTS.md) | banc de charge jetable, résultats avant/après, reproduction |
| [Test de charge avec écritures](scripts/loadtest/RESULTS-ecritures.md) | 70 utilisateurs dont 20 qui écrivent, 40 min sur le cluster de production |
| [Test de charge de 2 h avec workflows](scripts/loadtest/RESULTS-workflows-2h.md) | 100 utilisateurs, 25 jobs de workflow simultanés, 80 médias, 2 ingests : avant / après correctifs |
| [Test de charge de 3 h avec workflows](scripts/loadtest/RESULTS-workflows-3h.md) | 200 utilisateurs, 202 jobs de workflow, 120 médias : résultats, défauts trouvés et correctifs |
| [Test de charge de 5 h](scripts/loadtest/RESULTS-5h.md) | 200 utilisateurs, 123 jobs de workflow, 158 médias dont 8 de 30 min, 2 ingests : résultats et lecture |
| [Test avec des vidéos de 30 min](scripts/loadtest/RESULTS-longs-medias.md) | 4 vidéos longues en même temps : effet des passages regroupés sur la durée des workflows |
| [Tests de pannes](scripts/pannes/RESULTS.md) | 18 pannes d'un ou deux services pendant de vrais traitements : tout repart sans intervention |

## Stack technique

| Couche | Technologies |
|---|---|
| Application | Python 3.12 (image `python:3.12-slim`, Debian), FastAPI, SQLAlchemy 2, Alembic, interface web sans framework (modules JavaScript natifs) |
| Données | PostgreSQL 18, Valkey 9 (compatible Redis, licence BSD), stockage S3 (MinIO), Elasticsearch 8.19 |
| Médias | FFmpeg, ffprobe, GStreamer (MXL), NVENC facultatif |
| Déploiement | Docker Compose (serveur unique), Docker Swarm (cluster), Traefik 3.8 (HTTPS en production) |
| Observabilité | Grafana 12, Loki 3.5, Alloy 1.10, Prometheus 3.7, Alertmanager 0.29, Jaeger 2 |

## Développement

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
python -m pytest                     # tests unitaires et d'API
```

Les tests de migration et de recherche réelle s'exécutent si `TEST_DATABASE_URL` et `TEST_ES_URL` sont définis.
Les tests `test_real_*` lancent le vrai FFmpeg de la machine : il doit inclure **libx264** (l'image `media` l'a ; sous
Fedora, `ffmpeg-free` ne l'a pas, utiliser le paquet `ffmpeg` de RPM Fusion).
Commandes complètes et vérification de bout en bout : [docs/development.md](docs/development.md).

## Contribuer

Les contributions sont les bienvenues : lisez [CONTRIBUTING.md](CONTRIBUTING.md) et le [code de conduite](CODE_OF_CONDUCT.md). Les
changements sont suivis dans [CHANGELOG.md](CHANGELOG.md). Pour signaler une faille de
sécurité, suivez [SECURITY.md](SECURITY.md) plutôt que d'ouvrir une issue publique.

## Licence

Theia est distribué sous licence [Apache 2.0](LICENSE). Voir aussi [NOTICE](NOTICE) et la liste des
[composants tiers et de leurs licences](THIRD_PARTY.md) : certains services utilisés à côté de Theia, comme
Elasticsearch, ne sont pas sous une licence open source au sens de l'OSI.
