<div align="center">

# Theia

**Media Asset Management open source pour la télévision et la production audiovisuelle**

Importer, indexer, rechercher, prévisualiser et diffuser vos médias, avec des droits par dossier
et des traitements FFmpeg isolés.

[![Licence Apache 2.0](https://img.shields.io/badge/licence-Apache%202.0-blue.svg)](LICENSE)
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
> (upload, SRT, RTMP, SMB/NFS), search, H.264 proxies, per-folder permissions, and a visual workflow engine (transcoding, QC,
> transcription, delivery, archive and partial restore). It runs on Docker Compose or Docker Swarm. The web interface is available in English and
> French; the documentation is in French. Issues and pull requests in English are welcome.

> **État du projet** : version 0.x, en développement actif. Sauvegardez avant chaque mise à jour.

---

## Fonctionnalités

**Médiathèque**

- Dépôt par l'interface ou l'API, liste ou mosaïque, aperçu sans quitter la liste
- Lecteur avec timecode SMPTE, forme d'onde et raccourcis de montage
- Recherche rapide en français, recherche avancée (est, n'est pas, contient…), ID court de 6 caractères (`K8M3QZ`)
- Dossiers repliables, sélection et glisser-déposer de plusieurs médias
- Versions de l'original, champs descriptifs à votre main, transcription cliquable
- **Subclips** : des extraits IN / OUT qui sont de vrais médias, sans copie de l'original
- **Projets de montage** Premiere Pro, After Effects et DaVinci Resolve, avec versions et dossier complet ;
  panneaux Premiere Pro et After Effects (bêta)

**Entrées et sorties**

- Ingest **SRT** et **RTMP / RTMPS** avec REC / STOP et planification, visible en direct ; **MXL** (bêta)
- Stockages **SMB / NFS** indexés sur place, sans déplacer les fichiers
- **[Agent d'ingest](ingest-agent/README.md)** (Windows, macOS, Linux) : décharge les cartes caméra avec copie vérifiée, aperçu des rushes, et envoie
  les clips choisis dans le dossier INGEST
- **Send to** : livraison au playout au profil PAD, avec rapport de conformité
- **Archivage** vers SFTP, FTP, S3 ou un NAS, restauration complète ou d'un seul extrait
- **Conduites** de la rédaction par MOS : vidéos prêtes ou manquantes, statuts renvoyés à la rédaction
- SFTP, FTPS, S3, Aspera et serveurs **TAMS** par les workflows ; API [TAMS](docs/api.md#tams) en lecture seule

**Traitements**

- Vignettes, proxys H.264 lisibles dans le navigateur, format pivot au choix
- Chaque job FFmpeg dans son propre conteneur isolé ; carte NVIDIA utilisée si elle est là
- **Workflows** visuels : plus de 60 briques à relier (transcodage, contrôle qualité, sonie, sous-titres, OCR, transcription,
  livraison, archivage, validation par une personne, script Python…)
- **Fichiers maîtres** : AVC-Intra, JPEG 2000, AS-11, IMF, DCP, médias Avid ; montage depuis une EDL
- Sous-titres EBU-STL et SCC, extraction du Teletext et du CEA-608 ; comparaison de deux fichiers image par image

**Administration**

- Droits par dossier, groupes, annuaire **AD / LDAP**, compte d'entreprise **OpenID Connect**, double authentification,
  journal d'audit, tokens d'API
- HTTPS, sauvegardes programmées et restauration depuis l'interface, réplique de la base
- Statistiques d'activité (heures ingérées, livrées, stockées) et journal de diffusion du playout
- Tableaux de bord **Grafana**, logs, alertes par courriel ou Matrix, contrôle d'intégrité des originaux

**Performances** : 200 utilisateurs simultanés et 25 workflows en parallèle pendant 3 h, sur deux petits serveurs, avec 95 % des requêtes
en moins de 63 ms ([test de charge](scripts/loadtest/RESULTS-workflows-3h.md)).
Test le plus récent : [6 h avec 4 enregistrements continus](scripts/loadtest/RESULTS-6h-fonctions.md), 49 enregistrements réussis sur 49.

## Démarrage rapide

**Prérequis** : Linux x86-64, Docker Engine ≥ 26, Docker Compose v2 ≥ 2.24.4.

### Sur un serveur (recommandé)

```bash
git clone https://github.com/Vadort/Theia.git /opt/mam && cd /opt/mam
scripts/install.sh --check     # vérifie les prérequis, ne modifie rien
scripts/install.sh             # installe et démarre la pile complète (propose les réglages au lancement)
scripts/install.sh --hardware  # matériel des serveurs et configuration conseillée, ne modifie rien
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

Avec des workers, chaque conteneur FFmpeg est créé sur un worker (24 au plus par worker), l'ingest SRT et RTMP
tourne sur le premier, et un stockage SMB/NFS ajouté dans l'interface est monté sur tous les nœuds. Prérequis : accès SSH par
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
   transcoder ── ffmpeg-launcher ── conteneurs FFmpeg (24 au plus)
   search-sync ── PostgreSQL → Elasticsearch ─────┘
   ingest ◀── SRT, RTMP, MXL        storage-mounter ──▶ NAS SMB/NFS
```

- **PostgreSQL** est la source de vérité. **Elasticsearch** n'est qu'un index, reconstructible à tout moment.
- Les workers ne gardent aucun état local durable. Les fichiers vont dans le stockage objet S3 (MinIO), les états
  dans PostgreSQL.
- Les tâches passent par des **files Valkey** (protocole Redis), avec un nombre de tentatives limité, une protection anti-doublon et
  la reprise des tâches abandonnées.

Rôle détaillé de chaque service : **[docs/services.md](docs/services.md)**.

## Documentation

**Installer et exploiter**

| Guide | Pour |
|---|---|
| [Guide administrateur (PDF)](docs/Theia-guide-administrateur.pdf) | l'essentiel pour installer, régler, protéger et dépanner, avec schémas |
| [Installation](docs/installation.md) | installer sur un serveur, mettre à jour, dépanner |
| [Déploiement Docker Swarm](docs/deployment.md) | plusieurs serveurs, HTTPS, sauvegarde et restauration |
| [Configuration](docs/configuration.md) | toutes les variables, par thème |
| [Logs, supervision et alertes](docs/observability.md) | être prévenu et trouver la cause d'un problème |

**Utiliser**

| Guide | Pour |
|---|---|
| [Guide utilisateur (PDF)](docs/Theia-guide-utilisateur.pdf) | les gestes de tous les jours, avec schémas |
| [Interface web](docs/interface.md) | les écrans et les raccourcis clavier |
| [Utilisateurs et droits](docs/access-control.md) | comptes, dossiers, groupes, annuaire, tokens |
| [Ingest, stockages et envois](docs/ingest.md) | SRT, RTMP, MXL, SMB / NFS, Send to, subclips, projets |
| [Workflows](docs/workflows.md) | créer un workflow, toutes les briques |

**Comprendre et développer**

| Guide | Pour |
|---|---|
| [Services](docs/services.md) | le rôle de chaque conteneur, le parcours d'un média |
| [Schéma complet (PDF)](docs/Theia-services-et-cycle-de-vie.pdf) | le cycle de vie d'un média, étape par étape |
| [Traitement des médias](docs/media-processing.md) | conteneurs FFmpeg, carte graphique, format pivot |
| [API](docs/api.md) | dépôt, recherche, métadonnées, TAMS |
| [Développement](docs/development.md) | arborescence, tests, choix techniques |

**Mesures** : [banc de performance](scripts/bench/RESULTS.md), [tests de pannes](scripts/pannes/RESULTS.md), tests de charge de
[2 h](scripts/loadtest/RESULTS-workflows-2h.md), [3 h](scripts/loadtest/RESULTS-workflows-3h.md), 5 h ([1](scripts/loadtest/RESULTS-5h.md), [2](scripts/loadtest/RESULTS-5h-proxys.md), [3](scripts/loadtest/RESULTS-5h-sans-subclips.md)) et
[6 h, tour des fonctions](scripts/loadtest/RESULTS-6h-fonctions.md),
[écritures](scripts/loadtest/RESULTS-ecritures.md), [vidéos longues](scripts/loadtest/RESULTS-longs-medias.md).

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
node --test tests/ui/*.test.mjs      # tests de l'interface
```

Les tests se lancent sur votre machine : le dépôt n'a pas d'intégration continue.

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
