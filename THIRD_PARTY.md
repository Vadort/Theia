# Composants tiers et licences

Theia est distribué sous licence [Apache 2.0](LICENSE). Il s'appuie sur des composants tiers qui restent sous leurs
propres licences, listées ci-dessous. Ce document est informatif ; il ne remplace pas les textes de licence de chaque
projet.

Trois cas sont à distinguer :

1. **Code tiers inclus dans ce dépôt** : redistribué avec Theia, sa licence et son avis d'attribution sont fournis.
2. **Dépendances Python** : téléchargées à l'installation (`requirements.lock`), jamais copiées dans le dépôt.
3. **Logiciels des images Docker et services d'infrastructure** : installés à la construction des images ou
   téléchargés depuis leur registre officiel au déploiement. Ils tournent comme des programmes séparés et ne sont
   pas modifiés.

## 1. Code tiers inclus dans le dépôt

| Composant | Version | Licence | Emplacement |
|---|---|---|---|
| [Swagger UI](https://github.com/swagger-api/swagger-ui) (`swagger-ui-dist`) | 5.17.14 | Apache-2.0 | `mam/api/swagger/` (avec `LICENSE` et `NOTICE` d'origine, non modifiés) |

L'interface web de Theia n'utilise aucune bibliothèque, police ni image tierce.

## 2. Dépendances Python

Versions épinglées dans `requirements.lock`. Toutes sont compatibles avec Apache 2.0.

| Paquet | Version | Licence |
|---|---|---|
| alembic | 1.20.1 | MIT |
| annotated-doc | 0.0.7 | MIT |
| annotated-types | 0.8.0 | MIT |
| anyio | 4.16.0 | MIT |
| asgiref | 3.13.0 | BSD-3-Clause |
| bcrypt | 5.1.0 | Apache-2.0 |
| boto3 | 1.44.11 | Apache-2.0 |
| botocore | 1.44.11 | Apache-2.0 |
| certifi | 2026.11.20 | MPL-2.0 |
| cffi | 2.1.1 | MIT-0 |
| charset-normalizer | 3.5.3 | MIT |
| click | 8.5.1 | BSD-3-Clause |
| cryptography | 50.0.2 | Apache-2.0 OR BSD-3-Clause |
| docker | 7.1.0 | Apache-2.0 |
| elastic-transport | 8.19.1 | Apache-2.0 |
| elasticsearch | 8.19.3 | Apache-2.0 |
| fastapi | 0.165.0 | MIT |
| googleapis-common-protos | 1.76.0 | Apache-2.0 |
| h11 | 0.16.0 | MIT |
| httptools | 0.9.0 | MIT |
| idna | 3.20 | BSD-3-Clause |
| invoke | 3.0.3 | BSD-2-Clause |
| jmespath | 1.1.0 | MIT |
| ldap3 | 2.9.1 | LGPL-3.0 |
| Mako | 1.4.3 | MIT |
| MarkupSafe | 3.0.4 | BSD-3-Clause |
| opentelemetry-api | 1.45.2 | Apache-2.0 |
| opentelemetry-exporter-http-transport | 0.66b2 | Apache-2.0 |
| opentelemetry-exporter-otlp-common | 0.66b2 | Apache-2.0 |
| opentelemetry-exporter-otlp-proto-common | 1.45.2 | Apache-2.0 |
| opentelemetry-exporter-otlp-proto-http | 1.45.2 | Apache-2.0 |
| opentelemetry-instrumentation | 0.66b2 | Apache-2.0 |
| opentelemetry-instrumentation-asgi | 0.66b2 | Apache-2.0 |
| opentelemetry-instrumentation-fastapi | 0.66b2 | Apache-2.0 |
| opentelemetry-instrumentation-sqlalchemy | 0.66b2 | Apache-2.0 |
| opentelemetry-proto | 1.45.2 | Apache-2.0 |
| opentelemetry-sdk | 1.45.2 | Apache-2.0 |
| opentelemetry-semantic-conventions | 0.66b2 | Apache-2.0 |
| opentelemetry-util-http | 0.66b2 | Apache-2.0 |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause |
| paramiko | 5.1.0 | LGPL-2.1 |
| prometheus_client | 0.26.0 | Apache-2.0 AND BSD-2-Clause |
| protobuf | 7.36.2 | BSD-3-Clause |
| psycopg | 3.3.9 | LGPL-3.0 |
| psycopg-binary | 3.3.9 | LGPL-3.0 |
| pyasn1 | 0.6.5 | BSD-2-Clause |
| pycparser | 3.12 | BSD-3-Clause |
| pydantic | 2.14.4 | MIT |
| pydantic_core | 2.50.5 | MIT |
| PyJWT | 2.15.1 | MIT |
| PyNaCl | 1.6.2 | Apache-2.0 |
| python-dateutil | 2.9.0.post0 | Apache-2.0 OR BSD-3-Clause |
| python-dotenv | 1.2.4 | BSD-3-Clause |
| python-multipart | 0.0.34 | Apache-2.0 |
| PyYAML | 6.0.4 | MIT |
| redis | 8.2.0 | MIT |
| regex | 2026.12.19 | Apache-2.0 |
| requests | 2.34.2 | Apache-2.0 |
| s3transfer | 0.19.3 | Apache-2.0 |
| segno | 1.6.6 | BSD-3-Clause |
| six | 1.17.0 | MIT |
| SQLAlchemy | 2.1.9 | MIT |
| starlette | 1.10.0 | BSD-3-Clause |
| typing_extensions | 4.16.0 | PSF-2.0 |
| typing-inspection | 0.4.5 | MIT |
| urllib3 | 2.8.0 | MIT |
| uvicorn | 0.54.0 | BSD-3-Clause |
| uvloop | 0.23.0 | Apache-2.0 OR MIT |
| watchfiles | 1.3.0 | MIT |
| websockets | 17.4 | BSD-3-Clause |
| wrapt | 2.5.2 | BSD-2-Clause |
| xxhash | 3.8.2 | BSD-2-Clause |

**LGPL (`psycopg`, `psycopg-binary`, `ldap3`, `paramiko`)** : utilisées comme bibliothèques, sans modification et sans copie de
leur code dans Theia. La LGPL le permet dans un projet sous une autre licence. Si vous modifiez ces bibliothèques
et distribuez la version modifiée, la LGPL s'applique à vos modifications.

## 3. Logiciels inclus dans les images Docker de Theia

Construites par le `Dockerfile` à partir des paquets Debian et des sources officielles.

| Composant | Image | Licence | Remarque |
|---|---|---|---|
| Python 3.12 (`python:3.12-slim`, Debian) | toutes | PSF-2.0 ; paquets Debian sous leurs licences | image de base |
| [FFmpeg](https://ffmpeg.org) (paquet Debian, avec libx264) | `media`, `media-mxl` | **GPL-2.0-or-later** | compilé avec des composants GPL |
| [bmx](https://github.com/ebu/bmx) (EBU), v1.7 | `media`, `media-mxl` | BSD-3-Clause | outils MXF `raw2bmx`, `mxf2raw` |
| [asdcplib](https://github.com/cinecert/asdcplib) (CineCert), 2.13.2 | `media` | BSD-3-Clause | outil `asdcp-wrap` : pistes MXF des DCP |
| [OpenJPEG](https://www.openjpeg.org) (paquet Debian `libopenjp2-tools`) | `media` | BSD-2-Clause | `opj_compress` : JPEG 2000 aux profils IMF et cinéma |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) 1.2.1, avec CTranslate2 4.9.4, onnxruntime, tokenizers, PyAV | `media` | MIT (CTranslate2 MIT, onnxruntime MIT, tokenizers Apache-2.0, PyAV BSD-3-Clause) | brique « Transcription », environnement séparé `/opt/whisper` |
| [NVIDIA cuBLAS](https://pypi.org/project/nvidia-cublas-cu12/) 12.8 (`nvidia-cublas-cu12`) | `media` | Licence NVIDIA (propriétaire, redistribution autorisée) — seule exception non libre, comme le pilote NVIDIA | Whisper sur GPU (CTranslate2 en CUDA), `/opt/whisper` ; inutilisé sans GPU NVIDIA |
| Modèles [Whisper](https://github.com/openai/whisper) base et small (conversion CTranslate2 `Systran/faster-whisper-*`) | `media` | MIT | intégrés à l'image (aucun téléchargement à l'exécution) |
| [MediaConch](https://mediaarea.net/MediaConch) (paquet Debian `mediaconch`, avec MediaInfoLib) | `media` | GPL-3.0-or-later OR MPL-2.0 (MediaInfoLib BSD-2-Clause) | brique « Conformité de livraison », programme séparé appelé en ligne de commande (aucun lien avec le code de Theia) |
| [Tesseract](https://github.com/tesseract-ocr/tesseract) (paquets Debian `tesseract-ocr`, `-fra`, `-eng`, avec Leptonica) | `media` | Apache-2.0 (Leptonica BSD-2-Clause) | brique « Texte à l'image (OCR) », programme séparé appelé en ligne de commande |
| [MXL](https://github.com/dmf-mxl/mxl) (Media eXchange Layer) | `media-mxl` | Apache-2.0 | SDK et greffon GStreamer |
| [GStreamer](https://gstreamer.freedesktop.org) (paquets Debian) | `media-mxl` | LGPL-2.1-or-later | enregistrement MXL |
| cifs-utils, nfs-common (paquets Debian) | `mounter` | GPL-2.0 / GPL-3.0 | montage SMB/NFS |

**FFmpeg et la GPL** : publier le code source de Theia n'entraîne aucune obligation liée à FFmpeg. En revanche,
**distribuer les images construites** (registre public, archive) revient à distribuer des binaires GPL : il faut alors
donner accès au code source correspondant. Pour des paquets Debian non modifiés, l'indication des paquets et de leur
version, avec le lien vers les sources Debian (<https://sources.debian.org>), est la pratique courante. Pour éviter
la GPL, il faudrait une version de FFmpeg compilée sans composants GPL (LGPL), donc sans libx264.

## 4. Services d'infrastructure (images officielles, non modifiées)

Ces services ne font pas partie de Theia : Docker les télécharge depuis leur registre au déploiement, et Theia ne
communique avec eux que par le réseau. Leurs licences ne s'étendent pas au code de Theia. Certaines ne sont **pas
des licences open source au sens de l'OSI** : elles autorisent l'usage interne, mais limitent notamment leur
revente sous forme de service hébergé.

| Service | Image | Licence | Usage |
|---|---|---|---|
| PostgreSQL | `postgres:18-alpine` ; `pg_dump`, `pg_restore` et libpq 18 repris de `postgres:18-trixie` dans l'image `mam-media` | PostgreSQL License | base de données, sauvegardes |
| Valkey (compatible Redis) | `valkey/valkey:9-alpine` | BSD-3-Clause | files de tâches, cache |
| Elasticsearch | `elasticsearch:8.19.27` | **Elastic License 2.0 ou SSPLv1** (non OSI) | recherche |
| MinIO (build Chainguard) | `cgr.dev/chainguard/minio` | AGPL-3.0 | stockage objet S3 |
| Grafana | `grafana/grafana:12.3.0` | AGPL-3.0 | tableaux de bord |
| Loki | `grafana/loki:3.5.5` | AGPL-3.0 | logs |
| Grafana Alloy | `grafana/alloy:v1.10.2` | Apache-2.0 | collecte des logs |
| Prometheus, Alertmanager, node-exporter | `prom/*` | Apache-2.0 | métriques, alertes |
| Exporters Elasticsearch et PostgreSQL | `prometheuscommunity/*` | Apache-2.0 | métriques |
| Exporter Redis | `oliver006/redis_exporter` | MIT | métriques |
| cAdvisor | `ghcr.io/google/cadvisor` | Apache-2.0 | métriques des conteneurs |
| Jaeger | `jaegertracing/jaeger:2.23.0` | Apache-2.0 | traces |
| Traefik (Swarm, production) | `traefik:v3.8.3` | MIT | routage HTTPS |
| Générateur de test MXL (démo seulement) | `ghcr.io/cbcrc/test-generator` | voir [le dépôt d'origine](https://github.com/cbcrc/mxl-hands-on) | `docker-compose.mxl-demo.yml` |

**À retenir pour un usage commercial** :

- **Elasticsearch** : l'usage interne (votre propre installation de Theia) est permis. Proposer Theia **comme service
  hébergé à des clients** demande de relire sa licence ; Elasticsearch 8.16 et suivants proposent aussi l'AGPL-3.0.
  Les files de tâches utilisent Valkey (BSD), et non plus Redis 7.4 (RSALv2 ou SSPLv1).
- **AGPL (MinIO, Grafana, Loki)** : utilisés sans modification, ils n'imposent rien. Si vous les modifiez et les
  exposez à des utilisateurs par le réseau, vous devez publier vos modifications.

- **TAMS** (BBC, Apache-2.0) : schémas JSON officiels de l'API copiés sans modification dans `tests/fixtures/tams/`, avec leur licence ;
  employés par les tests seulement, absents des images.

- **IBM Aspera** (`ascp`, propriétaire) : ni inclus ni téléchargé. Theia le lance comme programme séparé si l'exploitant l'a installé, avec sa propre licence.
  Ne l'ajouter ni au dépôt ni aux images. Aspera est une marque d'IBM ; Theia n'est pas affilié à IBM.

## Mettre à jour cette liste

À chaque modification de `requirements.lock`, du `Dockerfile` ou des images des fichiers Compose et Swarm :

```bash
.venv/bin/python scripts/third_party_licenses.py    # tableau des dépendances Python (à recopier au § 2)
```

`tests/test_third_party.py` échoue si une dépendance de `requirements.lock` n'apparaît pas dans ce fichier.
