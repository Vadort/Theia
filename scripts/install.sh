#!/usr/bin/env bash
# Installation de Theia sur un serveur unique avec Docker Compose. Guide complet : docs/installation.md.
#
#   scripts/install.sh [options]          installe ou met à niveau la pile Compose du dossier courant du dépôt
#   scripts/install.sh --check            vérifie seulement les prérequis (aucune modification)
#
# En interactif (terminal, sans --yes), le script pose lui-même les questions : mode local ou production, composants
# (logs, supervision, Swagger, GPU, MXL), réseau et environnement, nom de Grafana et certificat en production,
# capacité et mémoire des services, rétentions, ressources par service, médias MinIO, identifiants Grafana et
# Traefik. Chaque groupe affiche les valeurs en place (Entrée : inchangé) ; une option donnée n'est pas redemandée.
# Le mode de déploiement (--swarm, --compose, --worker, --replicas, --worker-replicas) se choisit par option.
#
# Options (toutes facultatives ; une nouvelle exécution reprend les valeurs déjà présentes dans .env) :
#   --api-bind ADRESSE       adresse d'écoute de l'interface et de l'API sur l'hôte (défaut 0.0.0.0 : réseau local)
#   --api-port PORT          port publié de l'interface et de l'API (défaut 8000)
#   --consoles-bind ADRESSE  adresse d'écoute de Grafana (3000 : métriques, logs, traces), console authentifiée
#                            (défaut 0.0.0.0 : réseau local, http://IP:PORT ; 127.0.0.1 : tunnel SSH)
#   --storage-root CHEMIN    dossier de l'hôte où les stockages SMB/NFS sont montés (défaut /srv/mam/storages)
#   --env NOM                environnement inscrit dans les logs : production (défaut), staging, development
#   --ffmpeg-max N           conteneurs FFmpeg simultanés, 1 à 12 (défaut 4 ; 12 avec plusieurs --worker),
#                            pour tout le cluster en Swarm
#   --ffmpeg-gpu-max N|auto  conteneurs FFmpeg sur GPU (NVENC) EN PLUS des places CPU, 0 à 8 (défaut auto : 4 si un
#                            GPU NVIDIA est utilisable, 0 avec --no-gpu) ; ils prennent peu de CPU (décodage, filtres
#                            et encodage sur le GPU) et ne bloquent plus les places CPU (par nœud FFmpeg)
#   --profile NOM            réglages de capacité : standard (défauts) ou station (poste puissant, ex. 12 cœurs et
#                            16 Go : API 4 processus, 5 conteneurs FFmpeg, Elasticsearch 1g, PostgreSQL 1g,
#                            MinIO 1g, API 2g). Les options ci-dessous l'emportent sur le profil.
#   --api-workers N          processus de l'API, 1 à 16 (défaut 2)
#   --api-memory TAILLE      limite mémoire de l'API, ex. 2g (défaut : 1g, ou 512m par processus si plus)
#   --es-heap TAILLE         mémoire (tas Java) d'Elasticsearch, ex. 4g (défaut 512m) ; limite du conteneur : le double
#   --pg-memory TAILLE       limite mémoire de PostgreSQL, ex. 4g (défaut 512m) ; cache réglé en conséquence
#                            (shared_buffers = 1/4, effective_cache_size = 3/4)
#   --minio-memory TAILLE    limite mémoire de MinIO, ex. 2g (défaut 768m)
#   --minio-dir CHEMIN       dossier des médias MinIO sur l'hôte (nœud data), ex. /mnt/medias/theia-minio, au lieu
#                            du volume Docker ; « docker » : retour au volume Docker. Sans option, le script détecte
#                            un disque séparé de celui de Docker et propose d'y placer les médias (copie des médias
#                            existants, volume d'origine conservé). Mémorisé (MINIO_DATA_DIR)
#   --minio-max-size TAILLE  espace maximal des médias dans MinIO, ex. 500g ou 2t ; 0 : sans limite. Demandé au
#                            lancement (proposition : 90 % de l'espace libre du disque des médias). À la limite,
#                            nouveaux dépôts et enregistrements d'ingest refusés avec un message clair ; alerte
#                            Grafana à 80 % (MINIO_MAX_SIZE, mémorisé)
#   --ffmpeg-memory TAILLE   mémoire de chaque conteneur FFmpeg (FFMPEG_CONTAINER_MEMORY, défaut 768m)
#   --transcoder-cpus N / --transcoder-memory TAILLE    transcoder (TRANSCODER_CPUS, TRANSCODER_MEMORY)
#   --ingest-cpus N / --ingest-memory TAILLE            ingest SRT/MXL (INGEST_CPUS, INGEST_MEMORY)
#   --indexer-cpus N / --indexer-memory TAILLE          indexer (INDEXER_CPUS, INDEXER_MEMORY)
#   --workflow-cpus N / --workflow-memory TAILLE        moteur de workflows (WORKFLOW_CPUS, WORKFLOW_MEMORY)
#   --whisper-memory TAILLE                             grand conteneur (FFMPEG_CONTAINER_MEMORY_LARGE) ; la transcription
#                                                       Whisper, sur GPU obligatoire, prend FFMPEG_CONTAINER_MEMORY_GPU
#   --prometheus-memory TAILLE / --loki-memory TAILLE   supervision (PROMETHEUS_MEMORY, LOKI_MEMORY)
#                            CPU : 0.5 à 16 par pas de 0,5 ; mémoire : 128m à 64g. Compose : écrits dans .env ;
#                            Swarm : dans les réglages du cluster (prioritaires sur local.env). Conservés d'une
#                            exécution à l'autre ; aussi proposés au lancement (« ressources par service »).
#   --ingest-bind ADRESSE    adresse d'écoute des ports SRT (défaut 127.0.0.1 ; 0.0.0.0 pour recevoir du réseau)
#   --ingest-ports MIN-MAX   plage de ports UDP SRT (défaut 9000-9003)
#   --public-host HÔTE       IP ou nom du serveur affiché aux émetteurs SRT (défaut : détection automatique)
#   --no-logs                sans Loki + Alloy (logs dans Grafana, installés par défaut ; implique --no-monitoring)
#   --no-monitoring          sans Grafana, Prometheus, Alertmanager, Jaeger, exporters (installés par défaut)
#   --no-swagger             sans documentation interactive de l'API /docs (activée par défaut)
#   --ffmpeg-cpus N|auto     CPU attribués à chaque conteneur FFmpeg (transcodages, contrôle PAD), par pas de 0,5,
#                            de 0.5 à 16. auto (défaut, mémorisé) : CPU du serveur ÷ places FFmpeg, entre 1 et 8 ;
#                            les places effectives ne dépassent jamais CPU du serveur ÷ cette valeur
#   --no-gpu                 sans détection ni configuration NVIDIA : transcodage et contrôle PAD sur CPU
#                            (FFMPEG_NVENC=off, FFMPEG_OPENCL=off, FFMPEG_WHISPER_GPU=off)
#   --grafana-user NOM       administrateur Grafana (défaut : valeur de .env, sinon « admin » ; demandé en interactif)
#   --grafana-password-file FICHIER
#                            mot de passe administrateur Grafana lu dans ce fichier (1re ligne) : exécution sans
#                            terminal. Sinon, saisie masquée et confirmée ; jamais en argument de commande.
#   --reset-grafana-credentials
#                            Grafana déjà installé : remplace son nom et son mot de passe administrateur (confirmation)
#   --traefik-user NOM       production : utilisateur du tableau de bord Traefik (défaut : précédent, sinon « admin » ;
#                            demandé en interactif)
#   --traefik-password-file FICHIER
#                            production : mot de passe du tableau de bord Traefik lu dans ce fichier (1re ligne).
#                            Sinon, saisie masquée et confirmée ; sans terminal : aléatoire
#   --reset-traefik-credentials
#                            production déjà installée : remplace l'utilisateur et le mot de passe du tableau de bord
#   --mxl-domain CHEMIN      ingest MXL (Media eXchange Layer, mémoire partagée) : domaine MXL de l'hôte. ACTIVÉ PAR
#                            DÉFAUT avec /dev/shm/mxl ; construit l'image d'ingest avec le SDK MXL (20 à 40 min la
#                            première fois, MXL_MIN_FREE_GB Go libres requis, 10 par défaut ; sinon MXL n'est pas
#                            activé pour cette exécution, sans être mémorisé). Compose et --swarm ; en Swarm, domaine
#                            du nœud de l'ingest (premier --worker s'il y en a) : les applications MXL y tournent
#   --no-mxl                désactive l'ingest MXL (choix mémorisé)
#   --with-logs, --with-monitoring, --with-swagger, --with-gpu
#                            réactivent un composant désactivé lors d'une exécution précédente
#   --swarm                  cluster Docker Swarm détecté (nœud manager) : installe Theia en mode Swarm, avec réplicas
#                            (scripts/swarm.sh : images, secrets, pile « mam », montage, vérification). Sans cette
#                            option, le script le propose en interactif ; avec --yes, il reste en Compose.
#   --worker [USER@]HÔTE     Swarm avec workers (implique --swarm ; répétable, ou liste A,B : 4 au plus) : ce serveur
#                            devient le manager (PostgreSQL, Redis, MinIO, Elasticsearch, supervision, API, indexer),
#                            chaque HÔTE un worker FFmpeg (ses conteneurs FFmpeg y sont créés ; 12 au plus pour tout le
#                            cluster), le PREMIER porte aussi l'ingest SRT (ports UDP publiés sur lui). Le script
#                            initialise le cluster si besoin (après accord), fait rejoindre les workers par SSH (clé
#                            requise : ssh-copy-id), pose les étiquettes, copie les images (docker save | ssh docker
#                            load) et démarre un service de montage SMB/NFS sur chaque nœud : un stockage ajouté dans
#                            l'interface est monté automatiquement sur tous. Pare-feu jamais
#                            modifié : 2377/tcp, 7946/tcp+udp et 4789/udp doivent être ouverts entre les nœuds.
#                            En interactif, PREMIÈRE question du script (sans --https ni --no-https) : mode local
#                            ou production ; en production, nom DNS et accès par adresse IP. Sans cluster ni
#                            --worker, la production propose de créer un Swarm à un nœud sur ce serveur.
#   --https HÔTE             Swarm en PRODUCTION (implique --swarm) : HTTPS par Traefik sur ce nom (MAM_HOST), seul
#                            point d'entrée (80 → 443) ; overlay chiffré. Grafana sur grafana.HÔTE (--grafana-host).
#                            Sans --tls-cert : certificat signé par une autorité locale (secrets/tls/ca.pem, à importer
#                            dans les navigateurs), renouvelé automatiquement. Choix mémorisé (--no-https : retour au
#                            HTTP sur le port --api-port). Le nom doit pointer vers le manager (DNS ou /etc/hosts)
#   --grafana-host HÔTE      nom HTTPS de Grafana (défaut : grafana.HÔTE de --https)
#   --https-ip IP[,IP]|auto|off
#                            production : accès AUSSI par adresse IP (https://IP pour Theia, https://IP:3000 pour
#                            Grafana ; adresses ajoutées au certificat auto-signé). auto (défaut) : adresse du
#                            manager dans le cluster ; off : par le nom seulement. Demandé en interactif ; mémorisé
#                            (MAM_HOST_IPS de deploy/swarm/production.env)
#   --tls-cert FICHIER --tls-key FICHIER
#                            certificat réel (chaîne complète PEM) et sa clé, au lieu du certificat auto-signé
#   --no-https               Swarm en HTTP direct (port --api-port), sans Traefik
#   --compose                reste en Docker Compose même si un cluster Swarm est détecté (sans question)
#   --replicas N             Swarm : réplicas de l'API, 1 à 8 (défaut 2 ; répartis par le maillage de routage)
#   --worker-replicas N      Swarm : réplicas de l'indexer et du transcoder, 1 à 4 (défaut 1 ; la limite FFmpeg
#                            reste globale)
#   --no-build               ne reconstruit pas les images (relance seule)
#   --no-start               prépare la configuration sans démarrer la pile
#   --logs-retention JOURS   logs dans Grafana / Loki (défaut 7)
#   --audit-retention JOURS  journal d'audit, page Activité et Loki (défaut 90 ; 0 : sans limite)
#   --jobs-retention JOURS   jobs terminés : Send to, scans, workflows et leurs fichiers (défaut 30 ; 0 : conservés)
#   --metrics-retention DURÉE
#                            métriques Prometheus, ex. 15d ou 4w (défaut 15d)
#   --proxy-height LIGNES    hauteur maximale des proxys H.264 (défaut 576 : SD ; 720, 1080…)
#   --set CLÉ=VALEUR         tout autre réglage non secret de .env.example (répétable), ex. --set PROXY_CRF=26 :
#                            écrit par le script dans .env (Compose) ou deploy/swarm/mam.env (Swarm), sans édition
#                            à la main. Refusé pour un secret, une variable inconnue ou une variable qui a son option.
#   --settings               affiche les réglages proposés (valeurs actuelles) et les variables acceptées par --set
#                            Sans --yes, dans un terminal, le script demande d'abord de confirmer que la configuration
#                            (.env existant) est correcte, puis affiche ces réglages et API_WORKERS, API_MEMORY,
#                            FFMPEG_MAX_CONTAINERS, et propose de les modifier (Entrée : valeur inchangée).
#   -y, --yes                pas de question (exécution automatisée)
#   --check                  prérequis seulement
#
# Ce que fait le script, dans l'ordre : prérequis → .env (secrets aléatoires, jamais affichés) → override des
# ports → dossier des stockages → GPU NVIDIA (pilote vérifié, NVIDIA Container Toolkit installé si absent) →
# construction des images → démarrage (migrations appliquées par l'api) → comptes des logs/supervision →
# vérification (/health, /ready, encodage d'essai NVENC, analyse d'essai OpenCL et transcription d'essai Whisper sur GPU
# dans un conteneur de job, page de première configuration).
#
# Choix mémorisés dans .env (MAM_INSTALL_LOGS, MAM_INSTALL_MONITORING, MAM_INSTALL_SWAGGER, MAM_INSTALL_GPU) :
# option fournie > choix d'une exécution précédente > défaut (tout activé).
#
# Idempotent : un .env existant n'est jamais réécrit (seules les variables absentes sont ajoutées) ; un override
# écrit à la main (sans la marque du script) n'est jamais remplacé ; les images, volumes et données sont conservés.
# Ne touche ni au pare-feu ni aux stockages. Seule modification du système : avec un GPU NVIDIA dont le pilote
# fonctionne, installation de nvidia-container-toolkit (dépôt officiel NVIDIA ou paquets de la distribution),
# `nvidia-ctk runtime configure --runtime=docker` et redémarrage de Docker — uniquement si ce n'est pas déjà fait,
# après confirmation (ou --yes). Pilote NVIDIA jamais installé par le script.
# Ne crée aucun compte applicatif : l'administrateur initial se crée dans le navigateur (page de configuration).
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)

# --- Affichage --------------------------------------------------------------------------------------------
STEP=0
step() { STEP=$((STEP + 1)); printf '\n\033[1m[%d] %s\033[0m\n' "$STEP" "$*"; }
ok()   { printf '  \033[32mOK\033[0m    %s\n' "$*"; }
info() { printf '  ..    %s\n' "$*"; }
warn() { printf '  \033[33mATTENTION\033[0m %s\n' "$*"; WARNINGS+=("$*"); }
die()  { printf '\n\033[31mERREUR\033[0m %s\n' "$*" >&2; exit 1; }
WARNINGS=()
MANUAL=()
# shellcheck source=lib/diagnose.sh
. scripts/lib/diagnose.sh   # cause probable et remède d'un service qui ne démarre pas (logs)

# --- Options -----------------------------------------------------------------------------------------------
API_BIND= CONSOLES_BIND_OPT= API_PORT= STORAGE_ROOT= MAM_ENV_OPT= FFMPEG_MAX= FFMPEG_GPU_MAX= FFMPEG_CPUS_OPT= INGEST_BIND_OPT= INGEST_PORTS= PUBLIC_HOST=
GF_USER_OPT= GF_PASS_FILE= GF_RESET=0 MXL_OPT=
TF_USER_OPT= TF_PASS_FILE= TF_RESET=0
PROFILE= API_WORKERS_OPT= API_MEMORY_OPT= ES_HEAP_OPT= PG_MEMORY_OPT= MINIO_MEMORY_OPT= MINIO_DIR_OPT= MINIO_MAX_OPT=
MODE_OPT= REPLICAS_OPT= WORKER_REPLICAS_OPT= WORKER_OPT= WORKERS=()
HTTPS_OPT= GRAFANA_HOST_OPT= TLS_CERT_OPT= TLS_KEY_OPT= HTTPS_IP_OPT=
OPT_LOGS= OPT_MON= OPT_SWAGGER= OPT_GPU= BUILD=1 START=1 YES=0 CHECK_ONLY=0
SETS=() SHOW_SETTINGS=0 PUBLIC_HOST_CLEAR=0
ENV_FILE=.env
APP_CURL=() PROD_GRAFANA_HOST=   # Swarm en production : options curl vers Traefik (ce serveur), nom HTTPS de Grafana
# Ressources par service : CLÉ|option|cpu ou mem|description. Option dédiée ou réponse au lancement ; Compose : .env,
# Swarm : réglages du cluster (lus après local.env, qui fixe déjà FFMPEG_CONTAINER_MEMORY), conservés à la relance.
# Sans valeur : défaut du service (fichiers Compose / de pile).
RESOURCES=(
  "FFMPEG_CONTAINER_MEMORY|--ffmpeg-memory|mem|mémoire de chaque conteneur FFmpeg (pivots HD : 2g)"
  "TRANSCODER_CPUS|--transcoder-cpus|cpu|CPU du transcoder (pilotage des jobs, proxys en direct)"
  "TRANSCODER_MEMORY|--transcoder-memory|mem|mémoire du transcoder"
  "INGEST_CPUS|--ingest-cpus|cpu|CPU de l'ingest SRT/MXL (4 au moins pour MXL en Full HD)"
  "INGEST_MEMORY|--ingest-memory|mem|mémoire de l'ingest SRT/MXL"
  "INDEXER_CPUS|--indexer-cpus|cpu|CPU de l'indexer (métadonnées, scans de stockages)"
  "INDEXER_MEMORY|--indexer-memory|mem|mémoire de l'indexer"
  "WORKFLOW_CPUS|--workflow-cpus|cpu|CPU du moteur de workflows"
  "WORKFLOW_MEMORY|--workflow-memory|mem|mémoire du moteur de workflows (384m par défaut)"
  "FFMPEG_CONTAINER_MEMORY_LARGE|--whisper-memory|mem|mémoire d'un grand conteneur (3g par défaut ; Whisper sur GPU : FFMPEG_CONTAINER_MEMORY_GPU)"
  "PROMETHEUS_MEMORY|--prometheus-memory|mem|mémoire de Prometheus (métriques)"
  "LOKI_MEMORY|--loki-memory|mem|mémoire de Loki (logs)"
)
declare -A RES_OPT=()
res_key() { local s; for s in "${RESOURCES[@]}"; do [ "$(cut -d'|' -f2 <<< "$s")" = "$1" ] && { printf '%s' "${s%%|*}"; return 0; }; done; return 1; }
res_kind() { local s; for s in "${RESOURCES[@]}"; do [ "${s%%|*}" = "$1" ] && { cut -d'|' -f3 <<< "$s"; return 0; }; done; }
res_ok() {   # res_ok CLÉ VALEUR : CPU 0.5 à 16 par pas de 0,5 ; mémoire 128m à 64g
  if [ "$(res_kind "$1")" = cpu ]; then [[ "$2" =~ ^([0-9]{1,2})(\.[05])?$ ]] && awk -v v="$2" 'BEGIN{exit !(v >= 0.5 && v <= 16)}'
  else local v=${2,,} mb; [[ "$v" =~ ^([0-9]{1,6})([mg])$ ]] || return 1
    mb=${BASH_REMATCH[1]}; [ "${BASH_REMATCH[2]}" = g ] && mb=$((mb * 1024)); [ "$mb" -ge 128 ] && [ "$mb" -le 65536 ]; fi
}
need_arg() { [ -n "${2:-}" ] || die "option $1 : valeur manquante"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --api-bind) need_arg "$@"; API_BIND=$2; shift ;;
    --api-port) need_arg "$@"; API_PORT=$2; shift ;;
    --consoles-bind) need_arg "$@"; CONSOLES_BIND_OPT=$2; shift ;;
    --grafana-user) need_arg "$@"; GF_USER_OPT=$2; shift ;;
    --grafana-password-file) need_arg "$@"; GF_PASS_FILE=$2; shift ;;
    --reset-grafana-credentials) GF_RESET=1 ;;
    --traefik-user) need_arg "$@"; TF_USER_OPT=$2; shift ;;
    --traefik-password-file) need_arg "$@"; TF_PASS_FILE=$2; shift ;;
    --reset-traefik-credentials) TF_RESET=1 ;;
    --mxl-domain) need_arg "$@"; MXL_OPT=$2; shift ;;
    --no-mxl) MXL_OPT=off ;;
    --storage-root) need_arg "$@"; STORAGE_ROOT=$2; shift ;;
    --env) need_arg "$@"; MAM_ENV_OPT=$2; shift ;;
    --ffmpeg-max) need_arg "$@"; FFMPEG_MAX=$2; shift ;;
    --ffmpeg-gpu-max) need_arg "$@"; FFMPEG_GPU_MAX=${2,,}; shift ;;
    --ffmpeg-cpus) need_arg "$@"; FFMPEG_CPUS_OPT=$2; shift ;;
    --profile) need_arg "$@"; PROFILE=$2; shift ;;
    --swarm) MODE_OPT=swarm ;;
    --compose) MODE_OPT=compose ;;
    --https) need_arg "$@"; HTTPS_OPT=$2; MODE_OPT=swarm; shift ;;
    --no-https) HTTPS_OPT=off ;;
    --grafana-host) need_arg "$@"; GRAFANA_HOST_OPT=$2; shift ;;
    --https-ip) need_arg "$@"; HTTPS_IP_OPT=$2; shift ;;
    --tls-cert) need_arg "$@"; TLS_CERT_OPT=$2; shift ;;
    --tls-key) need_arg "$@"; TLS_KEY_OPT=$2; shift ;;
    --replicas) need_arg "$@"; REPLICAS_OPT=$2; shift ;;
    --worker-replicas) need_arg "$@"; WORKER_REPLICAS_OPT=$2; shift ;;
    --worker) need_arg "$@"; IFS=', ' read -r -a _w <<< "$2"; WORKERS+=("${_w[@]}"); shift ;;
    --api-workers) need_arg "$@"; API_WORKERS_OPT=$2; shift ;;
    --api-memory) need_arg "$@"; API_MEMORY_OPT=$2; shift ;;
    --es-heap) need_arg "$@"; ES_HEAP_OPT=$2; shift ;;
    --pg-memory) need_arg "$@"; PG_MEMORY_OPT=$2; shift ;;
    --minio-memory) need_arg "$@"; MINIO_MEMORY_OPT=$2; shift ;;
    --ingest-bind) need_arg "$@"; INGEST_BIND_OPT=$2; shift ;;
    --ingest-ports) need_arg "$@"; INGEST_PORTS=$2; shift ;;
    --public-host) need_arg "$@"; PUBLIC_HOST=$2; shift ;;
    --with-logs) OPT_LOGS=1 ;;
    --no-logs) OPT_LOGS=0; OPT_MON=0 ;;
    --with-monitoring) OPT_MON=1; OPT_LOGS=1 ;;
    --no-monitoring) OPT_MON=0 ;;
    --with-swagger) OPT_SWAGGER=1 ;;
    --no-swagger) OPT_SWAGGER=0 ;;
    --with-gpu) OPT_GPU=auto ;;
    --no-gpu) OPT_GPU=off ;;
    --no-build) BUILD=0 ;;
    --no-start) START=0 ;;
    --set) need_arg "$@"; SETS+=("$2"); shift ;;
    --logs-retention) need_arg "$@"; SETS+=("LOGS_RETENTION_DAYS=$2"); shift ;;
    --audit-retention) need_arg "$@"; SETS+=("AUDIT_RETENTION_DAYS=$2"); shift ;;
    --jobs-retention) need_arg "$@"; SETS+=("JOBS_RETENTION_DAYS=$2"); shift ;;
    --metrics-retention) need_arg "$@"; SETS+=("PROMETHEUS_RETENTION=$2"); shift ;;
    --proxy-height) need_arg "$@"; SETS+=("PROXY_MAX_HEIGHT=$2"); shift ;;
    --minio-max-size) need_arg "$@"; MINIO_MAX_OPT=${2,,}; shift ;;
    --minio-dir) need_arg "$@"; MINIO_DIR_OPT=$2; shift ;;
    --settings) SHOW_SETTINGS=1 ;;
    -y|--yes) YES=1 ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
    --*-cpus|--*-memory)          # ressources par service (table RESOURCES, plus bas)
      _k=$(res_key "$1") || die "option inconnue : $1 (scripts/install.sh --help)"
      need_arg "$@"; RES_OPT[$_k]=${2,,}; shift ;;
    *) die "option inconnue : $1 (scripts/install.sh --help)" ;;
  esac
  shift
done

# Validation des valeurs fournies (jamais interprétées par le shell, écrites telles quelles dans .env).
is_ip() { [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] && for o in ${1//./ }; do [ "$o" -le 255 ] || return 1; done; }
is_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
[ -z "$API_BIND" ] || is_ip "$API_BIND" || die "--api-bind : adresse IPv4 attendue (ex. 0.0.0.0 ou 127.0.0.1)"
[ -z "$CONSOLES_BIND_OPT" ] || is_ip "$CONSOLES_BIND_OPT" || die "--consoles-bind : adresse IPv4 attendue (ex. 0.0.0.0 ou 127.0.0.1)"
# Liste explicite (pas d'intervalle A-Z : selon la locale, il inclut les lettres accentuées).
GF_CHARS='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
gf_user_ok() { [[ "$1" =~ ^[$GF_CHARS][$GF_CHARS._@-]{0,63}$ ]]; }
[ -z "$GF_USER_OPT" ] || gf_user_ok "$GF_USER_OPT" || die "--grafana-user : 1 à 64 caractères (lettres, chiffres, . _ @ -)"
[ -z "$GF_PASS_FILE" ] || [ -r "$GF_PASS_FILE" ] || die "--grafana-password-file : fichier illisible"
[ -z "$TF_USER_OPT" ] || gf_user_ok "$TF_USER_OPT" || die "--traefik-user : 1 à 64 caractères (lettres, chiffres, . _ @ -)"
[ -z "$TF_PASS_FILE" ] || [ -r "$TF_PASS_FILE" ] || die "--traefik-password-file : fichier illisible"
[ -z "$MXL_OPT" ] || [ "$MXL_OPT" = off ] || [[ "$MXL_OPT" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] \
  || die "--mxl-domain : chemin absolu attendu (lettres, chiffres, . _ / -), ex. /dev/shm/mxl"
[ -z "$API_PORT" ] || is_port "$API_PORT" || die "--api-port : port 1-65535 attendu"
# Nom DNS (au moins un point : mam.lan, mam.exemple.fr) ; jamais interprété, écrit dans production.env.
is_host() { [[ "$1" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$ ]] && [ ${#1} -le 253 ]; }
[ -z "$HTTPS_OPT" ] || [ "$HTTPS_OPT" = off ] || is_host "$HTTPS_OPT" || die "--https : nom DNS attendu (ex. mam.lan)"
[ -z "$GRAFANA_HOST_OPT" ] || is_host "$GRAFANA_HOST_OPT" || die "--grafana-host : nom DNS attendu (ex. grafana.mam.lan)"
[ -z "$TLS_CERT_OPT$TLS_KEY_OPT" ] || { [ -r "$TLS_CERT_OPT" ] && [ -r "$TLS_KEY_OPT" ]; } \
  || die "--tls-cert et --tls-key : les deux fichiers PEM, lisibles"
[ -z "$GRAFANA_HOST_OPT$TLS_CERT_OPT$HTTPS_IP_OPT" ] || [ "$HTTPS_OPT" != off ] || die "--grafana-host / --tls-cert / --https-ip : sans objet avec --no-https"
ip_list_ok() { local i; [ -n "$1" ] || return 1; for i in ${1//,/ }; do is_ip "$i" || return 1; done; }
case "$HTTPS_IP_OPT" in ""|auto|off) ;; *) ip_list_ok "$HTTPS_IP_OPT" || die "--https-ip : adresse(s) IPv4 séparées par des virgules, auto ou off" ;; esac
[ -z "$INGEST_BIND_OPT" ] || is_ip "$INGEST_BIND_OPT" || die "--ingest-bind : adresse IPv4 attendue"
if [ -n "$INGEST_PORTS" ]; then
  [[ "$INGEST_PORTS" =~ ^([0-9]+)-([0-9]+)$ ]] || die "--ingest-ports : format MIN-MAX attendu (ex. 9000-9003)"
  IP_MIN=${BASH_REMATCH[1]} IP_MAX=${BASH_REMATCH[2]}
  is_port "$IP_MIN" && is_port "$IP_MAX" && [ "$IP_MIN" -le "$IP_MAX" ] && [ $((IP_MAX - IP_MIN)) -lt 64 ] \
    || die "--ingest-ports : plage invalide (1-65535, MIN ≤ MAX, 64 ports au plus)"
fi
# Profil de capacité : valeurs de départ, chaque option explicite l'emporte.
case "$PROFILE" in
  "") ;;
  standard) : "${FFMPEG_MAX:=4}" "${API_WORKERS_OPT:=2}" "${API_MEMORY_OPT:=1g}" "${ES_HEAP_OPT:=512m}" "${PG_MEMORY_OPT:=512m}" "${MINIO_MEMORY_OPT:=768m}" ;;
  station)  : "${FFMPEG_MAX:=5}" "${API_WORKERS_OPT:=4}" "${API_MEMORY_OPT:=2g}" "${ES_HEAP_OPT:=1g}" "${PG_MEMORY_OPT:=1g}" "${MINIO_MEMORY_OPT:=1g}" ;;
  *) die "--profile : standard ou station" ;;
esac
# Tailles mémoire : nombre suivi de m ou g ; converties en Mo pour les contrôles.
size_mb() { local v=${1,,}; [[ "$v" =~ ^([0-9]{1,6})([mg])$ ]] || return 1
  if [ "${BASH_REMATCH[2]}" = g ]; then echo $((BASH_REMATCH[1] * 1024)); else echo "${BASH_REMATCH[1]}"; fi; }
check_size() {   # check_size OPTION VALEUR MIN_MO MAX_MO
  [ -z "$2" ] && return 0
  local mb; mb=$(size_mb "$2") || die "$1 : taille attendue, ex. 512m ou 4g"
  [ "$mb" -ge "$3" ] && [ "$mb" -le "$4" ] || die "$1 : entre $3 Mo et $(($4 / 1024)) Go"; }
check_size --api-memory "$API_MEMORY_OPT" 256 65536
check_size --es-heap "$ES_HEAP_OPT" 256 31744           # au-delà de ~31 Go, la JVM perd la compression des pointeurs
check_size --pg-memory "$PG_MEMORY_OPT" 256 131072
check_size --minio-memory "$MINIO_MEMORY_OPT" 256 65536
[ -z "$API_WORKERS_OPT" ] || { [[ "$API_WORKERS_OPT" =~ ^[0-9]{1,2}$ ]] && [ "$API_WORKERS_OPT" -ge 1 ] && [ "$API_WORKERS_OPT" -le 16 ]; } \
  || die "--api-workers : 1 à 16"
[ -z "$FFMPEG_MAX" ] || { [[ "$FFMPEG_MAX" =~ ^([1-9]|1[0-2])$ ]] || die "--ffmpeg-max : 1 à 12 (limite absolue : 12 conteneurs)"; }
[ -z "$FFMPEG_GPU_MAX" ] || { [[ "$FFMPEG_GPU_MAX" =~ ^(auto|[0-8])$ ]] || die "--ffmpeg-gpu-max : auto ou 0 à 8 (sessions NVENC simultanées)"; }
for _s in "${RESOURCES[@]}"; do
  IFS='|' read -r _k _o _t _d <<< "$_s"
  [ -z "${RES_OPT[$_k]+x}" ] || res_ok "$_k" "${RES_OPT[$_k]}" \
    || die "$_o : $([ "$_t" = cpu ] && echo "0.5 à 16 par pas de 0,5 (ex. 1.5)" || echo "taille entre 128m et 64g (ex. 512m, 2g)")"
done
# CPU par conteneur FFmpeg : auto, ou 0.5 à 16 par pas de 0,5.
valid_cpus() { [ "$1" = auto ] || { [[ "$1" =~ ^([0-9]{1,2})(\.[05])?$ ]] && awk -v v="$1" 'BEGIN{exit !(v >= 0.5 && v <= 16)}'; }; }
[ -z "$FFMPEG_CPUS_OPT" ] || valid_cpus "$FFMPEG_CPUS_OPT" || die "--ffmpeg-cpus : auto, ou 0.5 à 16 par pas de 0,5 (ex. 1.5)"
# auto : CPU du serveur ($CPUS, lu plus bas) ÷ places FFmpeg ($1), par pas de 0,5, entre 1 et 8.
ffmpeg_cpus_auto() { awk -v c="$CPUS" -v n="$1" 'BEGIN{v=int(c/n*2)/2; if(v<1)v=1; if(v>8)v=8; print v}'; }
[ -z "$REPLICAS_OPT" ] || [[ "$REPLICAS_OPT" =~ ^[1-8]$ ]] || die "--replicas : 1 à 8"
[ -z "$WORKER_REPLICAS_OPT" ] || [[ "$WORKER_REPLICAS_OPT" =~ ^[1-4]$ ]] || die "--worker-replicas : 1 à 4"
if [ ${#WORKERS[@]} -gt 0 ]; then
  # Plusieurs workers FFmpeg : la limite de 12 conteneurs vaut pour tout le cluster ; au-delà de 4 workers, chacun
  # n'aurait plus que 3 places au mieux (non testé, refusé).
  [ ${#WORKERS[@]} -le 4 ] || die "--worker : 4 workers au plus (limite de 12 conteneurs FFmpeg pour tout le cluster)"
  for _w in "${WORKERS[@]}"; do
    [[ "$_w" =~ ^([A-Za-z0-9._-]{1,32}@)?[A-Za-z0-9.-]{1,253}$ ]] || die "--worker : USER@HÔTE ou HÔTE attendu (ex. mam@192.168.1.83), reçu « $_w »"
  done
  [ "$(printf '%s\n' "${WORKERS[@]}" | sort -u | wc -l)" = ${#WORKERS[@]} ] || die "--worker : même worker indiqué deux fois"
  [ "$MODE_OPT" != compose ] || die "--worker exige le mode Swarm : incompatible avec --compose"
  MODE_OPT=swarm
  # Plusieurs workers : but = plus de transcodages en parallèle → limite du cluster à 12 sauf --ffmpeg-max.
  [ ${#WORKERS[@]} -lt 2 ] || FFMPEG_MAX=${FFMPEG_MAX:-12}
  WORKER_OPT=${WORKERS[0]}          # premier worker : ingest SRT (ports publiés, adresse annoncée), FFmpeg
fi
SSH_BIN=${MAM_SSH:-ssh}
# Lancé par sudo : ssh avec le compte appelant (sa clé ~/.ssh et ses known_hosts), pas avec ceux de root.
SSH_AS=(); [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] && [ -z "${MAM_SSH:-}" ] \
  && SSH_AS=(sudo -u "$SUDO_USER" -H --)
# Commande sur un worker, exécutée par sh quel que soit son shell de connexion (fish…) : voir rsh dans swarm.sh.
wsh_to() {
  local t=$1; shift; local b; b=$(printf '%s' "$*" | base64 -w0)
  "${SSH_AS[@]}" "$SSH_BIN" -o BatchMode=yes -o ConnectTimeout=10 "$t" "sh -c 'eval \"\$(echo $b | base64 -d)\"'"
}
wsh() { wsh_to "$WORKER_OPT" "$@"; }                                                         # … sur le premier
[ -z "$MAM_ENV_OPT" ] || [[ "$MAM_ENV_OPT" =~ ^[a-z][a-z0-9-]{0,30}$ ]] || die "--env : nom simple attendu (ex. production)"
[ -z "$STORAGE_ROOT" ] || [[ "$STORAGE_ROOT" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "--storage-root : chemin absolu sans espace ni caractère spécial"
[ -z "$PUBLIC_HOST" ] || [[ "$PUBLIC_HOST" =~ ^[A-Za-z0-9.-]{1,253}$ ]] || die "--public-host : IP ou nom d'hôte attendu"

# --- Réglages de l'application : options ci-dessus, --set CLÉ=VALEUR, ou questions au lancement ---------------
# Pour ne pas avoir à éditer .env (Compose) ni deploy/swarm/mam.env (Swarm) : le script y écrit lui-même les valeurs.
# Catalogue des réglages proposés au lancement : CLÉ|motif accepté|description.
SETTINGS=(
  "LOGS_RETENTION_DAYS|^[1-9][0-9]{0,3}$|logs dans Grafana / Loki, en jours"
  "AUDIT_RETENTION_DAYS|^[0-9]{1,4}$|journal d'audit (page Activité et Loki), en jours ; 0 = sans limite"
  "JOBS_RETENTION_DAYS|^[0-9]{1,4}$|jobs terminés (Send to, scans, workflows et leurs fichiers), en jours ; 0 = conservés"
  "PROMETHEUS_RETENTION|^[1-9][0-9]{0,4}[dhw]$|métriques Prometheus (ex. 15d, 4w)"
  "PROXY_MAX_HEIGHT|^[1-9][0-9]{2,3}$|hauteur maximale des proxys en lignes (576 = SD, 720, 1080)"
)
# Variables calculées par le script ou réglées par une option dédiée : --set les refuse (la valeur serait écrasée).
declare -A MANAGED=(
  [COMPOSE_FILE]=- [COMPOSE_PROJECT_NAME]=- [DATABASE_URL]=- [DOCKER_GID]=- [MAM_HTTP_PORT]=--api-port
  [MAM_API_BIND]=--api-bind [MAM_API_PORT]=--api-port [CONSOLES_BIND]=--consoles-bind [STORAGE_HOST_ROOT]=--storage-root
  [MAM_STORAGE_ROOT]=--storage-root [MAM_ENV]=--env [FFMPEG_MAX_CONTAINERS]=--ffmpeg-max [FFMPEG_MAX_GPU_CONTAINERS]=--ffmpeg-gpu-max [FFMPEG_CONTAINER_CPUS]=--ffmpeg-cpus
  [FFMPEG_NVENC]=--no-gpu [FFMPEG_OPENCL]=--no-gpu [FFMPEG_WHISPER_GPU]=--no-gpu [API_WORKERS]=--api-workers [API_MEMORY]=--api-memory
  [ES_JAVA_OPTS]=--es-heap [ES_MEMORY]=--es-heap [POSTGRES_MEMORY]=--pg-memory [POSTGRES_SHARED_BUFFERS]=--pg-memory
  [POSTGRES_EFFECTIVE_CACHE_SIZE]=--pg-memory [MINIO_MEMORY]=--minio-memory [INGEST_BIND]=--ingest-bind
  [INGEST_PORT_MIN]=--ingest-ports [INGEST_PORT_MAX]=--ingest-ports [INGEST_PUBLIC_HOST]=--public-host
  [API_DOCS_ENABLED]=--no-swagger [MXL_DOMAIN]=--mxl-domain [GRAFANA_ADMIN_USER]=--grafana-user
  [API_REPLICAS]=--replicas [INDEXER_REPLICAS]=--worker-replicas [TRANSCODER_REPLICAS]=--worker-replicas [MAM_WORKERS]=--worker
  # Valeurs internes : les changer après l'installation couperait l'accès aux données (base, médias, index).
  [POSTGRES_DB]=- [POSTGRES_USER]=- [REDIS_URL]=- [ES_URL]=- [ES_USERNAME]=- [ES_INDEX_ALIAS]=- [S3_ENDPOINT_URL]=-
  [S3_BUCKET]=- [S3_REGION]=- [FFMPEG_RUNNER]=-
  [MINIO_MAX_SIZE]=--minio-max-size [MINIO_DATA_DIR]=--minio-dir
)
for _s in "${RESOURCES[@]}"; do MANAGED[${_s%%|*}]=$(cut -d'|' -f2 <<< "$_s"); done
# CLÉ|motif|description : le motif peut contenir « | » (alternative) ; la description n'en contient jamais.
setting_field() {   # setting_field CLÉ 1|2|3
  local s r; for s in "${SETTINGS[@]}"; do
    [ "${s%%|*}" = "$1" ] || continue
    case $2 in 1) printf '%s\n' "${s%%|*}" ;; 3) printf '%s\n' "${s##*|}" ;; *) r=${s#*|}; printf '%s\n' "${r%|*}" ;; esac
    return 0
  done; return 0
}
setting_known() { grep -qE "^$1=" .env.example deploy/swarm/mam.env.example 2>/dev/null; }
setting_secret() { [[ "$1" =~ (PASSWORD|SECRET|TOKEN|_KEY$|ACCESS_KEY) ]] || grep -qE "^$1=change-me" .env.example; }
check_setting() {   # check_setting CLÉ VALEUR : refuse ce qui ne peut pas être réglé ainsi (message explicite)
  local k=$1 v=$2 re
  [[ "$k" =~ ^[A-Z][A-Z0-9_]*$ ]] || die "--set : CLÉ=VALEUR attendu (ex. --set LOGS_RETENTION_DAYS=14), reçu « $k »"
  [[ "$k" != MAM_INSTALL_* ]] || die "--set $k : choix mémorisé par le script, utiliser l'option correspondante (--help)"
  if [ -n "${MANAGED[$k]:-}" ]; then
    [ "${MANAGED[$k]}" = - ] && die "--set $k : valeur interne de l'installation, non modifiable par --set"
    die "--set $k : utiliser l'option ${MANAGED[$k]}"
  fi
  ! setting_secret "$k" || die "--set $k : secret, jamais en argument de commande (docs/installation.md, « Secrets »)"
  setting_known "$k" || die "--set $k : variable inconnue (réglages proposés et variables acceptées : scripts/install.sh --settings)"
  [[ "$v" =~ ^[A-Za-z0-9._:/@,+%-]*$ ]] || die "--set $k : valeur limitée aux lettres, chiffres et . _ : / @ , + % -"
  re=$(setting_field "$k" 2)
  [ -z "$re" ] || [[ "$v" =~ $re ]] || die "--set $k=$v : valeur invalide ($(setting_field "$k" 3))"
}
declare -A SET_VALUES=(); SET_KEYS=()
for _s in "${SETS[@]}"; do
  [[ "$_s" == *=* ]] || die "--set : CLÉ=VALEUR attendu, reçu « $_s »"
  check_setting "${_s%%=*}" "${_s#*=}"
  [ -n "${SET_VALUES[${_s%%=*}]+x}" ] || SET_KEYS+=("${_s%%=*}")
  SET_VALUES[${_s%%=*}]=${_s#*=}
done
# Valeur actuelle d'un réglage : --set/réponse > fichier de réglages > défaut de .env.example.
setting_value() {   # setting_value FICHIER CLÉ
  if [ -n "${SET_VALUES[$2]+x}" ]; then printf '%s' "${SET_VALUES[$2]}"; return; fi
  local v; v=$( { [ -f "$1" ] && grep -m1 "^$2=" "$1"; } || grep -m1 "^$2=" .env.example || true); printf '%s' "${v#*=}"
}
file_set() {   # file_set FICHIER CLÉ VALEUR : remplace ou ajoute (valeur validée en amont)
  local f=$1 k=$2 v=$3 tmp
  tmp=$(mktemp "$(dirname "$f")/.set.XXXXXX"); chmod --reference="$f" "$tmp" 2>/dev/null || chmod 600 "$tmp"
  if grep -q "^$k=" "$f"; then
    awk -v k="$k" -v v="$v" 'BEGIN{FS=OFS="="} $1==k && !d {print k "=" v; d=1; next} {print}' "$f" >"$tmp"
  else cat "$f" >"$tmp"; printf '%s=%s\n' "$k" "$v" >>"$tmp"; fi
  mv "$tmp" "$f"
}
# Capacité proposée au lancement : CLÉ|variable de l'option|description|défaut. Les réponses passent par les options
# --api-workers, --api-memory, --ffmpeg-max, --ffmpeg-cpus, --es-heap, --pg-memory et --minio-memory (mêmes contrôles
# et calculs) ; une option déjà donnée (ou fixée par --profile) n'est pas redemandée.
CAPACITY=(
  "API_WORKERS|API_WORKERS_OPT|processus de l'API, 1 à 16 (~400 Mo chacun)|2"
  "API_MEMORY|API_MEMORY_OPT|limite mémoire de l'API, ex. 1g ou 2g (auto : 512 Mo par processus, 1 Go au moins)|auto"
  "FFMPEG_MAX_CONTAINERS|FFMPEG_MAX|conteneurs FFmpeg simultanés, 1 à 12 (12 : limite absolue)|4"
  "FFMPEG_MAX_GPU_CONTAINERS|FFMPEG_GPU_MAX|conteneurs FFmpeg sur GPU (NVENC) en plus, 0 à 8 (auto : 4 si GPU NVIDIA, sinon 0)|auto"
  "FFMPEG_CPUS|FFMPEG_CPUS_OPT|CPU par conteneur FFmpeg : auto (CPU ÷ places, 1 à 8) ou 0.5 à 16 par pas de 0,5|auto"
  "ES_HEAP|ES_HEAP_OPT|tas Java d'Elasticsearch, ex. 1g (limite du conteneur : le double)|512m"
  "POSTGRES_MEMORY|PG_MEMORY_OPT|limite mémoire de PostgreSQL, ex. 1g (cache réglé en conséquence)|512m"
  "MINIO_MEMORY|MINIO_MEMORY_OPT|limite mémoire de MinIO, ex. 1g|768m"
)
capacity_current() {   # valeur en place : .env (Compose), sinon réglages du cluster (Swarm), sinon défaut
  local f v k=$1
  case $1 in FFMPEG_CPUS) k=MAM_INSTALL_FFMPEG_CPUS ;; ES_HEAP) k=ES_JAVA_OPTS ;; esac
  for f in "$ENV_FILE" deploy/swarm/local.override.env deploy/swarm/production.override.env; do
    v=$(grep -m1 "^$k=" "$f" 2>/dev/null | cut -d= -f2- | tr -d '"') && [ -n "$v" ] || continue
    if [ "$1" = ES_HEAP ]; then [[ "$v" =~ -Xmx([0-9]+[mMgG]) ]] || continue; v=${BASH_REMATCH[1]}; fi
    printf '%s' "${v,,}"; return
  done
  printf '%s' "$2"
}
gpu_places() {   # gpu_places auto|N : places GPU écrites (auto : 4 si le GPU n'est pas désactivé, sinon 0)
  if [ "$1" != auto ]; then printf '%s' "$1"
  elif [ "${GPU_MODE:-auto}" = off ]; then printf 0
  else printf 4; fi
}
capacity_ok() {   # capacity_ok CLÉ VALEUR
  local mb
  case $1 in
    API_WORKERS) [[ "$2" =~ ^([1-9]|1[0-6])$ ]] ;;
    API_MEMORY) [ "$2" = auto ] || { mb=$(size_mb "$2") && [ "$mb" -ge 256 ] && [ "$mb" -le 65536 ]; } ;;
    FFMPEG_MAX_CONTAINERS) [[ "$2" =~ ^([1-9]|1[0-2])$ ]] ;;
    FFMPEG_MAX_GPU_CONTAINERS) [[ "$2" =~ ^(auto|[0-8])$ ]] ;;
    FFMPEG_CPUS) valid_cpus "$2" ;;
    ES_HEAP) mb=$(size_mb "$2") && [ "$mb" -ge 256 ] && [ "$mb" -le 31744 ] ;;
    POSTGRES_MEMORY) mb=$(size_mb "$2") && [ "$mb" -ge 256 ] && [ "$mb" -le 131072 ] ;;
    MINIO_MEMORY) mb=$(size_mb "$2") && [ "$mb" -ge 256 ] && [ "$mb" -le 65536 ] ;;
  esac
}
res_current() {   # valeur en place d'une ressource : option/réponse > .env > réglages du cluster > local.env > « défaut »
  local f v; [ -z "${RES_OPT[$1]+x}" ] || { printf '%s' "${RES_OPT[$1]}"; return; }
  for f in "$ENV_FILE" deploy/swarm/local.override.env deploy/swarm/production.override.env; do
    v=$(grep -m1 "^$1=" "$f" 2>/dev/null | cut -d= -f2- | tr -d '"') && [ -n "$v" ] && { printf '%s' "${v,,}"; return; }
  done
  if [ ! -f "$ENV_FILE" ]; then v=$(grep -m1 "^$1=" deploy/swarm/local.env 2>/dev/null | cut -d= -f2- | tr -d '"') \
    && [ -n "$v" ] && { printf '%s' "${v,,}"; return; }; fi
  printf 'défaut'
}
# Au lancement (terminal, sans --yes ni --check) : réglages courants affichés, modification proposée (Entrée : inchangé).
ask_settings() {
  local f s k var desc def cur v re kind
  { [ "$YES" = 0 ] && [ "$CHECK_ONLY" = 0 ] && [ -t 0 ]; } || return 0
  f=$ENV_FILE; [ -f "$f" ] || [ ! -f deploy/swarm/mam.env ] || f=deploy/swarm/mam.env
  printf '\n\033[1mRéglages\033[0m (modifiables ici, ou par options : --help, --settings)\n'
  for s in "${CAPACITY[@]}"; do
    IFS='|' read -r k var desc def <<< "$s"
    if [ -n "${!var}" ]; then cur="${!var} (option)"; else cur=$(capacity_current "$k" "$def"); fi
    printf '  ..      %-22s %-8s %s\n' "$k" "$cur" "$desc"
  done
  for s in "${SETTINGS[@]}"; do
    k=${s%%|*}; printf '  ..      %-22s %-8s %s\n' "$k" "$(setting_value "$f" "$k")" "$(setting_field "$k" 3)"
  done
  printf '  Ressources par service :\n'
  for s in "${RESOURCES[@]}"; do
    IFS='|' read -r k var kind desc <<< "$s"; printf '  ..      %-24s %-8s %s\n' "$k" "$(res_current "$k")" "$desc"
  done
  confirm_soft "Modifier ces réglages ?" || return 0
  for s in "${CAPACITY[@]}"; do
    IFS='|' read -r k var desc def <<< "$s"
    [ -z "${!var}" ] || continue
    cur=$(capacity_current "$k" "$def")
    while :; do
      read -r -p "  ?     $k — $desc [$cur] : " v; v=${v:-$cur}; v=${v,,}
      capacity_ok "$k" "$v" && break; printf '  ..    valeur invalide, recommencer (Entrée : %s)\n' "$cur"
    done
    [ "$v" = "$cur" ] || { [ "$v" = auto ] && [ "$k" = API_MEMORY ]; } || printf -v "$var" '%s' "$v"
  done
  for s in "${SETTINGS[@]}"; do
    k=${s%%|*}; re=$(setting_field "$k" 2); desc=$(setting_field "$k" 3); cur=$(setting_value "$f" "$k")
    while :; do
      read -r -p "  ?     $k — $desc [$cur] : " v; v=${v:-$cur}
      [[ "$v" =~ $re ]] && break; printf '  ..    valeur invalide, recommencer (Entrée : %s)\n' "$cur"
    done
    if [ "$v" != "$cur" ]; then [ -n "${SET_VALUES[$k]+x}" ] || SET_KEYS+=("$k"); SET_VALUES[$k]=$v; fi
  done
  confirm_soft "Modifier les ressources par service (CPU, mémoire) ?" || return 0
  for s in "${RESOURCES[@]}"; do
    IFS='|' read -r k var kind desc <<< "$s"
    [ -z "${RES_OPT[$k]+x}" ] || continue                    # option déjà donnée : pas redemandée
    cur=$(res_current "$k")
    while :; do
      read -r -p "  ?     $k — $desc [$cur] : " v; v=${v:-$cur}; v=${v,,}
      [ "$v" = "$cur" ] && break
      res_ok "$k" "$v" && { RES_OPT[$k]=$v; break; }
      printf '  ..    valeur invalide (%s), recommencer (Entrée : %s)\n' "$([ "$kind" = cpu ] && echo "0.5 à 16, ex. 1.5" || echo "128m à 64g, ex. 2g")" "$cur"
    done
  done
}
apply_settings() {   # apply_settings FICHIER : écrit les réglages choisis (--set, options, réponses)
  local f=$1 k
  for k in "${SET_KEYS[@]}"; do
    [ "$(grep -m1 "^$k=" "$f" 2>/dev/null | cut -d= -f2-)" = "${SET_VALUES[$k]}" ] && continue
    file_set "$f" "$k" "${SET_VALUES[$k]}"; ok "réglage $k=${SET_VALUES[$k]} ($f)"
  done
}
# --- Médias MinIO : dossier de l'hôte (disque séparé) ou volume Docker, espace maximal ---------------------------
MINIO_MAX_RE='^(0|[1-9][0-9]{0,5}[gt])$'
MINIO_UID=${MAM_INSTALL_MINIO_UID:-65532}   # utilisateur de l'image MinIO (Chainguard, non root) ; variable réservée aux tests
minio_dir_ok() { [[ "$1" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] && [ "$1" != / ] && [[ "$1" != *..* ]]; }
minio_current_dir() {   # MINIO_DATA_DIR en place (vide : volume Docker) : .env (Compose), sinon réglages du cluster
  local f v
  for f in .env deploy/swarm/local.override.env deploy/swarm/production.override.env; do
    v=$(grep -m1 '^MINIO_DATA_DIR=' "$f" 2>/dev/null | cut -d= -f2- | tr -d '"') || true
    [ -z "$v" ] || { printf '%s' "$v"; return; }
  done
  printf 'volume Docker'
}
[ -z "$MINIO_MAX_OPT" ] || [[ "$MINIO_MAX_OPT" =~ $MINIO_MAX_RE ]] || die "--minio-max-size $MINIO_MAX_OPT : taille attendue, ex. 500g ou 2t (0 : sans limite)"
[ -z "$MINIO_DIR_OPT" ] || [ "$MINIO_DIR_OPT" = docker ] || minio_dir_ok "$MINIO_DIR_OPT" \
  || die "--minio-dir : chemin absolu sans espace ni caractère spécial attendu (ou « docker » pour le volume Docker)"
if [ "$SHOW_SETTINGS" = 1 ]; then
  _f=.env; [ -f "$_f" ] || _f=deploy/swarm/mam.env
  printf 'Réglages proposés au lancement (valeur actuelle : %s, sinon défaut) :\n' "$([ -f "$_f" ] && echo "$_f" || echo "défauts")"
  for _s in "${CAPACITY[@]}"; do
    IFS='|' read -r _k _v _d _def <<< "$_s"
    printf '  %-24s %-8s %s\n' "$_k" "$(capacity_current "$_k" "$_def")" "$_d"
  done
  for _s in "${SETTINGS[@]}"; do printf '  %-24s %-8s %s\n' "${_s%%|*}" "$(setting_value "$_f" "${_s%%|*}")" "$(setting_field "${_s%%|*}" 3)"; done
  printf '\nRessources par service (option dédiée ; « défaut » : valeur du service) :\n'
  for _s in "${RESOURCES[@]}"; do
    IFS='|' read -r _k _o _t _d <<< "$_s"; printf '  %-24s %-8s %-22s %s\n' "$_k" "$(res_current "$_k")" "$_o" "$_d"
  done
  printf '\nMédias MinIO (étape « Stockage des médias », --minio-dir, --minio-max-size) : dossier %s, espace maximal %s\n' \
    "$(minio_current_dir)" "$(setting_value "$_f" MINIO_MAX_SIZE)"
  printf '\nCapacité : --api-workers, --api-memory, --ffmpeg-max ; autres : options --*-retention, --proxy-height ou --set.\n'
  printf '\nAutres variables acceptées par --set CLÉ=VALEUR (non secrètes, sans option dédiée) :\n'
  grep -hoE '^[A-Z][A-Z0-9_]*=' .env.example deploy/swarm/mam.env.example | tr -d = | sort -u | while read -r _k; do
    [ -n "${MANAGED[$_k]:-}" ] || [[ "$_k" == MAM_INSTALL_* ]] || setting_secret "$_k" || [ -n "$(setting_field "$_k" 1)" ] || printf '%s\n' "$_k"
  done | paste -sd' ' | fold -s -w 110 | sed 's/^/  /'
  printf '\nSecrets : jamais par argument (docs/installation.md, « Secrets »).\n'
  exit 0
fi


# Confirmation qui n'arrête pas l'installation : non interactif sans --yes → « non ».
confirm_soft() { [ "$YES" = 1 ] && return 0; [ -t 0 ] || return 1; local r; read -r -p "  ?     $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]; }

confirm() {  # confirm "question" → 0 si oui
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || die "$1 — relancer avec --yes pour une exécution non interactive"
  local r; read -r -p "  ?     $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]
}

# --- Mode d'installation : PREMIÈRE question (terminal, sans --yes ni --check) ------------------------------------
# local : HTTP direct (Compose ou Swarm) ; production : HTTPS par Traefik (Docker Swarm), puis nom DNS et accès par
# adresse IP. Les réponses valent options (--no-https, --https NOM, --https-ip) ; une option donnée n'est pas demandée.
if [ "$YES" = 0 ] && [ "$CHECK_ONLY" = 0 ] && [ -t 0 ] && [ -z "$HTTPS_OPT" ] && [ "$MODE_OPT" != compose ] \
   && [ -z "$GRAFANA_HOST_OPT$TLS_CERT_OPT$HTTPS_IP_OPT" ]; then
  _prev=$(grep -h '^MAM_INSTALL_DEPLOY=' deploy/swarm/local.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)
  _def=1; [ "$_prev" = prod ] && _def=2
  printf '\n\033[1mMode d'"'"'installation\033[0m\n'
  printf '  1) local       HTTP direct : http://IP:%s (Grafana : http://IP:3000) ; réseau de confiance, essais\n' "${API_PORT:-8000}"
  printf '  2) production  HTTPS par Traefik (Docker Swarm) : nom DNS, certificat, HTTP redirigé, réseau interne chiffré\n'
  while :; do
    _r=""; read -r -p "  ?     Choix [1/2] (Entrée : $_def) " _r || _r=""
    case "${_r:-$_def}" in 1|local) HTTPS_OPT=off; break ;; 2|prod*) HTTPS_OPT=prod; break ;; esac
    printf '  Réponse attendue : 1 ou 2.\n'
  done
  if [ "$HTTPS_OPT" = prod ]; then
    MODE_OPT=swarm
    _pe=deploy/swarm/production.env
    _mh=$(grep -m1 '^MAM_HOST=' "$_pe" 2>/dev/null | cut -d= -f2- || true); [[ "$_mh" != *example.org ]] || _mh=""
    while :; do
      _r=""; read -r -p "  ?     Nom DNS de Theia (ex. mam.lan ; doit pointer vers ce serveur)${_mh:+ (Entrée : $_mh)} " _r || _r=""
      _r=${_r:-$_mh}; is_host "$_r" && { HTTPS_OPT=$_r; break; }
      printf '  Nom DNS attendu, avec au moins un point (ex. mam.lan, theia.exemple.fr).\n'
    done
    # Accès aussi par adresse IP : défaut oui, sauf refus lors d'une exécution précédente (MAM_HOST_IPS vide).
    _ips=$(grep -m1 '^MAM_HOST_IPS=' "$_pe" 2>/dev/null | cut -d= -f2- || true)
    _ipdef=o; grep -qs '^MAM_HOST_IPS=$' "$_pe" && _ipdef=n
    _ip=${_ips:-$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)}
    _r=""; read -r -p "  ?     Garder aussi l'accès par adresse IP (https://${_ip:-IP}, Grafana https://${_ip:-IP}:3000, Traefik :8443) ? [o/n] (Entrée : $_ipdef) " _r || _r=""
    if [[ "${_r:-$_ipdef}" =~ ^[oOyY] ]]; then HTTPS_IP_OPT=${_ips:-auto}; else HTTPS_IP_OPT=off; fi
  fi
  unset _prev _def _r _pe _mh _ips _ipdef _ip
fi

# Avertissement au lancement (terminal, sans --yes ni --check) : configuration à vérifier avant de continuer.
if [ "$YES" = 0 ] && [ "$CHECK_ONLY" = 0 ] && [ -t 0 ]; then
  printf '\n\033[33mATTENTION\033[0m  Vérifiez la configuration avant d'"'"'installer :\n'
  if [ -f "$ENV_FILE" ]; then
    printf '  - %s existe : ses valeurs (ports, ressources, rétentions, secrets…) sont conservées et appliquées ;\n' "$ENV_FILE"
    printf '    le relire si besoin (scripts/install.sh --settings affiche les réglages principaux).\n'
  else
    printf '  - aucun %s : il sera créé depuis .env.example, avec des secrets aléatoires ;\n' "$ENV_FILE"
  fi
  printf '  - réglages proposés juste après, et options du script (scripts/install.sh --help) ;\n'
  printf '  - secrets : jamais en option ; rotation décrite dans docs/installation.md, « Secrets ».\n'
  if ! confirm_soft "La configuration est-elle correcte ? Continuer l'installation ?"; then
    printf '\nInstallation annulée : rien n'"'"'a été modifié. Relancer après vérification.\n'; exit 0
  fi
fi
# --- Questions au lancement : composants, réseau, production ------------------------------------------
# Terminal, sans --yes ni --check : chaque groupe affiche les valeurs en place puis propose de les modifier (Entrée :
# valeur inchangée). Une option donnée en ligne de commande n'est pas redemandée ; une réponse vaut l'option (mêmes
# contrôles, même mémorisation). Les options restent utiles pour une exécution sans terminal (--yes). Le mode de
# déploiement (--swarm, --compose, --worker, --replicas, --worker-replicas) reste une décision passée en option.
inst_get() {   # inst_get CLÉ : valeur en place (.env, sinon réglages du cluster, sinon deploy/swarm/mam.env)
  local f v
  for f in "$ENV_FILE" deploy/swarm/local.override.env deploy/swarm/mam.env; do
    v=$(grep -m1 "^$1=" "$f" 2>/dev/null | cut -d= -f2- | tr -d '"') && [ -n "$v" ] && { printf '%s' "$v"; return; }
  done; return 0
}
ask_yn() {   # ask_yn "question" o|n → 0 si oui
  local r=""; read -r -p "  ?     $1 [o/n] (Entrée : $2) " r || r=""; [[ "${r:-$2}" =~ ^[oOyY] ]]; }
ask_val() {   # ask_val VARIABLE "question" VALEUR_ACTUELLE CONTRÔLE "valeur attendue" (Entrée : valeur actuelle)
  local r
  while :; do
    r=""; read -r -p "  ?     $2 [$3] : " r || die "saisie interrompue : rien n'a été modifié."; r=${r:-$3}
    "$4" "$r" && break; printf '  ..    valeur invalide : %s\n' "$5"
  done
  printf -v "$1" '%s' "$r"
}
on_off() { [ "$1" = 1 ] && echo oui || echo non; }
yn_def() { [ "$1" = 1 ] && echo o || echo n; }
ok_ip() { is_ip "$1"; }
ok_port() { is_port "$1"; }
ok_ports() { local a b; [[ "$1" =~ ^([0-9]{1,5})-([0-9]{1,5})$ ]] || return 1; a=$((10#${BASH_REMATCH[1]})) b=$((10#${BASH_REMATCH[2]}))
  is_port "$a" && is_port "$b" && [ "$a" -le "$b" ] && [ $((b - a)) -lt 64 ]; }
ok_pub() { [ "$1" = auto ] || [[ "$1" =~ ^[A-Za-z0-9.-]{1,253}$ ]]; }
ok_envname() { [[ "$1" =~ ^[a-z][a-z0-9-]{0,30}$ ]]; }
ok_dir() { [[ "$1" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] && [ "$1" != / ]; }
ok_host() { is_host "$1"; }
ok_file() { [ -n "$1" ] && [ -r "$1" ] && [ -f "$1" ]; }
ask_options() {
  { [ "$YES" = 0 ] && [ "$CHECK_ONLY" = 0 ] && [ -t 0 ]; } || return 0
  local v cur logs mon swag gpu mxl port bind cbind ibind iports pub envn sroot gh pe=deploy/swarm/production.env
  local compose=1; [ "$MODE_OPT" = swarm ] && compose=0
  local prod=0; [ -n "$HTTPS_OPT" ] && [ "$HTTPS_OPT" != off ] && prod=1

  # 1. Composants (choix mémorisés)
  logs=${OPT_LOGS:-$(inst_get MAM_INSTALL_LOGS)}; logs=${logs:-1}
  mon=${OPT_MON:-$(inst_get MAM_INSTALL_MONITORING)}; mon=${mon:-1}; [ "$logs" = 1 ] || mon=0
  swag=${OPT_SWAGGER:-$(inst_get MAM_INSTALL_SWAGGER)}; swag=${swag:-1}
  gpu=${OPT_GPU:-$(inst_get MAM_INSTALL_GPU)}; gpu=${gpu:-auto}
  mxl=${MXL_OPT:-$(inst_get MAM_INSTALL_MXL)}; mxl=${mxl:-/dev/shm/mxl}
  printf '\n\033[1mComposants\033[0m\n'
  printf '  ..      logs (Loki, Alloy) : %s ; supervision (Grafana, Prometheus, Jaeger) : %s ; Swagger /docs : %s\n' \
    "$(on_off "$logs")" "$(on_off "$mon")" "$(on_off "$swag")"
  printf '  ..      GPU NVIDIA (NVENC, NVDEC, OpenCL, Whisper) : %s ; ingest MXL : %s\n' "$([ "$gpu" = off ] && echo non || echo "oui si présent")" \
    "$([ "$mxl" = off ] && echo non || echo "oui ($mxl)")"
  if confirm_soft "Modifier les composants ?"; then
    if [ -z "$OPT_LOGS" ]; then
      if ask_yn "Logs dans Grafana (Loki, Alloy) ?" "$(yn_def "$logs")"; then OPT_LOGS=1; else OPT_LOGS=0 OPT_MON=0; fi
    fi
    if [ -z "$OPT_MON" ] && [ "$OPT_LOGS" != 0 ]; then
      if ask_yn "Supervision (Grafana, Prometheus, Alertmanager, Jaeger) ?" "$(yn_def "$mon")"; then OPT_MON=1; else OPT_MON=0; fi
    fi
    if [ -z "$OPT_SWAGGER" ]; then
      if ask_yn "Documentation interactive de l'API (/docs) ?" "$(yn_def "$swag")"; then OPT_SWAGGER=1; else OPT_SWAGGER=0; fi
    fi
    if [ -z "$OPT_GPU" ]; then
      if ask_yn "Utiliser un GPU NVIDIA s'il est présent (sinon : CPU seulement) ?" "$([ "$gpu" = off ] && echo n || echo o)"; then OPT_GPU=auto; else OPT_GPU=off; fi
    fi
    if [ -z "$MXL_OPT" ]; then
      if ask_yn "Ingest MXL (1re construction de l'image : 20 à 40 min, 10 Go libres) ?" "$([ "$mxl" = off ] && echo n || echo o)"; then
        cur=$mxl; [ "$cur" != off ] || cur=/dev/shm/mxl
        ask_val MXL_OPT "Domaine MXL (dossier en mémoire)" "$cur" ok_dir "chemin absolu, ex. /dev/shm/mxl"
      else MXL_OPT=off; fi
    fi
  fi

  # 2. Réseau, ingest SRT, environnement
  port=${API_PORT:-$(inst_get MAM_API_PORT)}; port=${port:-$(inst_get MAM_HTTP_PORT)}; port=${port:-8000}
  bind=${API_BIND:-$(inst_get MAM_API_BIND)}; bind=${bind:-0.0.0.0}
  cbind=${CONSOLES_BIND_OPT:-$(inst_get CONSOLES_BIND)}; cbind=${cbind:-0.0.0.0}
  ibind=${INGEST_BIND_OPT:-$(inst_get INGEST_BIND)}; ibind=${ibind:-127.0.0.1}
  iports=$INGEST_PORTS
  [ -n "$iports" ] || { v=$(inst_get INGEST_PORT_MIN); cur=$(inst_get INGEST_PORT_MAX); iports=${v:-9000}-${cur:-9003}; }
  pub=${PUBLIC_HOST:-$(inst_get INGEST_PUBLIC_HOST)}; pub=${pub:-auto}
  envn=${MAM_ENV_OPT:-$(inst_get MAM_ENV)}; envn=${envn:-production}
  sroot=${STORAGE_ROOT:-$(inst_get STORAGE_HOST_ROOT)}; sroot=${sroot:-$(inst_get MAM_STORAGE_ROOT)}; sroot=${sroot:-/srv/mam/storages}
  printf '\n\033[1mRéseau et environnement\033[0m\n'
  [ "$prod" = 1 ] || printf '  ..      port de l'"'"'interface : %s\n' "$port"
  [ "$compose" = 0 ] || printf '  ..      écoute (Compose) : interface %s, Grafana %s, SRT %s ports %s\n' "$bind" "$cbind" "$ibind" "$iports"
  printf '  ..      adresse SRT annoncée aux émetteurs : %s ; environnement des logs : %s ; montages SMB/NFS : %s\n' "$pub" "$envn" "$sroot"
  if confirm_soft "Modifier le réseau et l'environnement ?"; then
    if [ "$prod" = 0 ] && [ -z "$API_PORT" ]; then
      ask_val v "Port de l'interface et de l'API" "$port" ok_port "port 1 à 65535"; [ "$v" = "$port" ] || API_PORT=$v
    fi
    if [ "$compose" = 1 ]; then
      if [ -z "$API_BIND" ]; then
        ask_val v "Adresse d'écoute de l'interface (0.0.0.0 : réseau local ; 127.0.0.1 : ce serveur seul)" "$bind" ok_ip "adresse IPv4"
        [ "$v" = "$bind" ] || API_BIND=$v
      fi
      if [ -z "$CONSOLES_BIND_OPT" ]; then
        ask_val v "Adresse d'écoute de Grafana, port 3000 (127.0.0.1 : tunnel SSH)" "$cbind" ok_ip "adresse IPv4"
        [ "$v" = "$cbind" ] || CONSOLES_BIND_OPT=$v
      fi
      if [ -z "$INGEST_BIND_OPT" ]; then
        ask_val v "Adresse d'écoute SRT (0.0.0.0 pour recevoir du réseau)" "$ibind" ok_ip "adresse IPv4"
        [ "$v" = "$ibind" ] || INGEST_BIND_OPT=$v
      fi
      if [ -z "$INGEST_PORTS" ]; then
        ask_val v "Ports UDP SRT (MIN-MAX, 64 au plus)" "$iports" ok_ports "MIN-MAX, ex. 9000-9003"
        if [ "$v" != "$iports" ]; then INGEST_PORTS=$v; IP_MIN=$((10#${v%-*})) IP_MAX=$((10#${v#*-})); fi
      fi
    fi
    if [ -z "$PUBLIC_HOST" ]; then
      ask_val v "Adresse SRT annoncée aux émetteurs (IP ou nom ; auto : détection)" "$pub" ok_pub "IP, nom d'hôte ou auto"
      if [ "$v" = auto ]; then [ "$pub" = auto ] || PUBLIC_HOST_CLEAR=1; elif [ "$v" != "$pub" ]; then PUBLIC_HOST=$v; fi
    fi
    if [ -z "$MAM_ENV_OPT" ]; then
      ask_val v "Environnement inscrit dans les logs (production, staging, development…)" "$envn" ok_envname "nom simple en minuscules"
      [ "$v" = "$envn" ] || MAM_ENV_OPT=$v
    fi
    if [ -z "$STORAGE_ROOT" ]; then
      ask_val v "Dossier de l'hôte où les stockages SMB/NFS sont montés" "$sroot" ok_dir "chemin absolu sans espace"
      [ "$v" = "$sroot" ] || STORAGE_ROOT=$v
    fi
  fi

  # 3. Production (HTTPS par Traefik) : nom de Grafana, certificat
  if [ "$prod" = 1 ]; then
    gh=$GRAFANA_HOST_OPT
    if [ -z "$gh" ]; then
      gh=$(grep -m1 '^GRAFANA_HOST=' "$pe" 2>/dev/null | cut -d= -f2- || true)
      { is_host "$gh" && [[ "$gh" != *example.org ]]; } || gh=grafana.$HTTPS_OPT
    fi
    printf '\n\033[1mProduction (HTTPS)\033[0m\n'
    printf '  ..      Grafana : https://%s ; certificat : %s\n' "$gh" "$([ -n "$TLS_CERT_OPT" ] && echo "$TLS_CERT_OPT" || echo "actuel (autorité locale par défaut)")"
    if confirm_soft "Modifier le nom de Grafana ou le certificat ?"; then
      if [ -z "$GRAFANA_HOST_OPT" ]; then
        ask_val v "Nom HTTPS de Grafana (doit pointer vers ce serveur)" "$gh" ok_host "nom DNS, ex. grafana.mam.lan"
        [ "$v" = "$gh" ] || GRAFANA_HOST_OPT=$v
      fi
      if [ -z "$TLS_CERT_OPT" ] && ask_yn "Installer un certificat réel (fichiers PEM) au lieu de l'autorité locale ?" n; then
        ask_val TLS_CERT_OPT "Certificat (chaîne complète, PEM)" "" ok_file "fichier lisible"
        ask_val TLS_KEY_OPT "Clé privée du certificat (PEM)" "" ok_file "fichier lisible"
      fi
    fi
  fi
}
ask_options
ask_settings
# Réponses de capacité : mêmes contrôles que les options.
check_size --api-memory "$API_MEMORY_OPT" 256 65536

# --- .env : lecture et écriture sans l'interpréter (valeurs avec espaces, ex. ES_JAVA_OPTS) ------------------
env_get() { [ -f "$ENV_FILE" ] || return 0; grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2- || true; }
env_has() { [ -f "$ENV_FILE" ] && grep -q "^$1=" "$ENV_FILE"; }
env_del() {  # retire KEY de .env (migration)
  local tmp; tmp=$(mktemp "$ROOT/.env.XXXXXX"); chmod 600 "$tmp"
  grep -v "^$1=" "$ENV_FILE" >"$tmp" || true; mv "$tmp" "$ENV_FILE"
}
env_set() {  # remplace ou ajoute KEY=VALUE (valeur validée en amont, sans retour à la ligne)
  local k=$1 v=$2 tmp
  tmp=$(mktemp "$ROOT/.env.XXXXXX"); chmod 600 "$tmp"
  if grep -q "^$k=" "$ENV_FILE"; then
    awk -v k="$k" -v v="$v" 'BEGIN{FS=OFS="="} $1==k && !d {print k "=" v; d=1; next} {print}' "$ENV_FILE" >"$tmp"
  else
    cat "$ENV_FILE" >"$tmp"; printf '%s=%s\n' "$k" "$v" >>"$tmp"
  fi
  mv "$tmp" "$ENV_FILE"
}
rand_secret() { openssl rand -hex 24; }

# Composants : option > choix mémorisé dans .env > défaut (activé). Supervision sans logs : non proposée (Grafana
# affiche les logs de Loki dans ses tableaux de bord, ses liens et ses alertes).
choice() { local opt=$1 key=$2 def=$3 v; v=${opt:-$(env_get "$key")}
  [ -n "$v" ] || v=$(grep -h "^$key=" deploy/swarm/local.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)   # Swarm
  printf '%s' "${v:-$def}"; }
WITH_LOGS=$(choice "$OPT_LOGS" MAM_INSTALL_LOGS 1)
WITH_MON=$(choice "$OPT_MON" MAM_INSTALL_MONITORING 1)
WITH_SWAGGER=$(choice "$OPT_SWAGGER" MAM_INSTALL_SWAGGER 1)
GPU_MODE=$(choice "$OPT_GPU" MAM_INSTALL_GPU auto)
for v in WITH_LOGS WITH_MON WITH_SWAGGER; do [[ "${!v}" =~ ^[01]$ ]] || die "valeur MAM_INSTALL_* invalide dans .env pour $v : 0 ou 1 attendu."; done
[[ "$GPU_MODE" =~ ^(auto|off)$ ]] || die "MAM_INSTALL_GPU invalide dans .env : auto ou off attendu."
[ "$WITH_MON" = 1 ] && [ "$WITH_LOGS" = 0 ] && { [ "$OPT_MON" = 1 ] && WITH_LOGS=1 || WITH_MON=0; }

# =========================================================================================================
step "Prérequis"
[ "$(uname -s)" = Linux ] || die "Linux requis (montages SMB/NFS, propagation des montages)."
[ -f docker-compose.yml ] && [ -f .env.example ] && [ -f Dockerfile ] || die "lancer depuis une copie complète du dépôt (docker-compose.yml, .env.example)."
for c in docker openssl curl awk; do command -v "$c" >/dev/null || die "commande « $c » absente (voir docs/installation.md, « Prérequis »)."; done
ok "Linux, docker, openssl, curl"

docker info >/dev/null 2>&1 || die "Docker ne répond pas : démon arrêté, ou utilisateur $(id -un) hors du groupe « docker » (sudo usermod -aG docker $(id -un), puis se reconnecter)."
DV=$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo 0)
[ "${DV%%.*}" -ge 26 ] 2>/dev/null || die "Docker Engine ≥ 26 requis : montage d'un sous-dossier de volume dans les conteneurs FFmpeg (trouvé : $DV)."
ok "Docker Engine $DV"
# Après un reboot, les services (restart: unless-stopped) ne repartent que si le démon Docker démarre au boot.
SYSTEMCTL=${MAM_INSTALL_SYSTEMCTL:-systemctl}   # variable réservée aux tests du script
if command -v "$SYSTEMCTL" >/dev/null && [ -d /run/systemd/system ] || [ -n "${MAM_INSTALL_SYSTEMCTL:-}" ]; then
  if [ "$("$SYSTEMCTL" is-enabled docker 2>/dev/null)" = enabled ]; then ok "Docker démarré au boot (Theia repart après un redémarrage du serveur)"
  else warn "Docker n'est pas activé au démarrage : Theia ne repartira pas après un redémarrage du serveur (sudo systemctl enable docker)."
       MANUAL+=("Démarrage automatique : « sudo systemctl enable docker » pour que Theia reparte après un redémarrage du serveur (docs/configuration.md, « Redémarrage du serveur »)."); fi
fi
CV=$(docker compose version --short 2>/dev/null || true)
[ -n "$CV" ] || die "Docker Compose v2 absent (paquet docker-compose-plugin)."
ver_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }
ver_ge "${CV#v}" 2.24.4 || die "Docker Compose ≥ 2.24.4 requis (balise !override de l'override des ports ; trouvé : $CV)."
ok "Docker Compose $CV"

SOCK=${MAM_INSTALL_DOCKER_SOCK:-/var/run/docker.sock}   # variable réservée aux tests du script
SOCK_GID=$(stat -c %g "$SOCK" 2>/dev/null || true)
[ -n "$SOCK_GID" ] || die "$SOCK introuvable : le lanceur FFmpeg en a besoin."
ok "socket Docker (groupe $SOCK_GID)"

CPUS=${MAM_INSTALL_NPROC:-$(nproc)}; MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
MIN_MEM=6000; [ "$WITH_LOGS" = 1 ] && MIN_MEM=6500; [ "$WITH_MON" = 1 ] && MIN_MEM=7000
[ "$CPUS" -ge 4 ] && ok "$CPUS CPU" || warn "$CPUS CPU : 4 au minimum conseillés (transcodages lents ou en attente)."
[ "$MEM_MB" -ge "$MIN_MEM" ] && ok "$MEM_MB Mo de mémoire" || warn "$MEM_MB Mo de mémoire : environ $MIN_MEM Mo conseillés pour cette configuration."
DOCKER_ROOT=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)
FREE_GB=$(df -P -BG "$DOCKER_ROOT" 2>/dev/null | awk 'NR==2 {gsub("G","",$4); print $4}')
USE_PCT=$(df -P "$DOCKER_ROOT" 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}')
if [ "${FREE_GB:-0}" -lt 15 ]; then warn "${FREE_GB:-?} Go libres sous $DOCKER_ROOT : 15 Go au moins pour les images, plus les médias (MinIO)."
else ok "${FREE_GB} Go libres sous $DOCKER_ROOT"; fi
[ "${USE_PCT:-0}" -lt 85 ] || warn "disque Docker rempli à ${USE_PCT} % : Elasticsearch refuse d'allouer de nouveaux index à 90 % et passe en lecture seule à 95 %."

for m in cifs nfs; do
  if grep -qw "$m" /proc/filesystems || modinfo "$m" >/dev/null 2>&1; then ok "module noyau $m disponible"
  else warn "module noyau $m introuvable : stockages $( [ $m = cifs ] && echo SMB || echo NFS ) impossibles (paquet linux-modules-extra sur Ubuntu)."; fi
done

# Ports : libres, ou déjà tenus par cette pile (réexécution).
port_busy() { ss -Hltn "sport = :$1" 2>/dev/null | grep -q .; }
OWN=$(docker compose ps -q 2>/dev/null | wc -l || echo 0)
P=${API_PORT:-$(env_get MAM_API_PORT)}; P=${P:-8000}
if command -v ss >/dev/null && port_busy "$P" && [ "$OWN" -eq 0 ]; then die "port $P déjà utilisé par un autre programme : choisir --api-port."; fi
ok "port de l'interface : $P"

# =========================================================================================================
step "GPU NVIDIA (NVENC et décodage NVDEC des proxys et des briques, contrôle PAD OpenCL, transcription Whisper)"
# Résultat : GPU_STATE = off | none | nodriver | ready | unconfigured. « ready » = pilote fonctionnel et toolkit
# configuré dans Docker ; l'encodage réel est vérifié après le démarrage (conteneur de job + h264_nvenc).
GPU_STATE=none
PCI=${MAM_INSTALL_SYSFS_PCI:-/sys/bus/pci/devices}       # variables réservées aux tests du script
OS_RELEASE=${MAM_INSTALL_OS_RELEASE:-/etc/os-release}
NVSMI=${MAM_INSTALL_NVIDIA_SMI:-nvidia-smi}; NVCTK=${MAM_INSTALL_NVIDIA_CTK:-nvidia-ctk}
pci_nvidia() { local d; for d in "$PCI"/*; do
  [ "$(cat "$d/vendor" 2>/dev/null)" = 0x10de ] && [[ "$(cat "$d/class" 2>/dev/null)" == 0x03* ]] && return 0; done; return 1; }
runtime_ready() { command -v "$NVCTK" >/dev/null && docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q '"nvidia"'; }
os_family() { local id like; id=$( . "$OS_RELEASE" 2>/dev/null; echo "${ID:-}" ); like=$( . "$OS_RELEASE" 2>/dev/null; echo "${ID_LIKE:-}" )
  case " $id $like " in
    *" debian "*|*" ubuntu "*) echo apt ;;
    *" rhel "*|*" fedora "*|*" centos "*|*" rocky "*|*" almalinux "*|*" amzn "*) command -v dnf >/dev/null && echo dnf || echo yum ;;
    *" suse "*|*" opensuse "*|*" sles "*|*" opensuse-leap "*|*" opensuse-tumbleweed "*) echo zypper ;;
    *" arch "*) echo pacman ;;
    *) echo unsupported ;;
  esac; }
NV_REPO=https://nvidia.github.io/libnvidia-container
install_toolkit() {  # install_toolkit FAMILLE — dépôt officiel NVIDIA (Arch : paquet de la distribution)
  local fam=$1 key=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  case "$fam" in
    apt)
      curl -fsSL "$NV_REPO/gpgkey" | $SUDO gpg --batch --yes --dearmor -o "$key" &&
      curl -fsSL "$NV_REPO/stable/deb/nvidia-container-toolkit.list" \
        | sed "s#deb https://#deb [signed-by=$key] https://#g" \
        | $SUDO tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null &&
      $SUDO apt-get update -qq && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nvidia-container-toolkit ;;
    dnf|yum)
      curl -fsSL "$NV_REPO/stable/rpm/nvidia-container-toolkit.repo" | $SUDO tee /etc/yum.repos.d/nvidia-container-toolkit.repo >/dev/null &&
      $SUDO "$fam" install -y -q nvidia-container-toolkit ;;
    zypper)
      { zypper lr 2>/dev/null | grep -q nvidia-container-toolkit || $SUDO zypper -q ar "$NV_REPO/stable/rpm/nvidia-container-toolkit.repo"; } &&
      $SUDO zypper -q --gpg-auto-import-keys install -y nvidia-container-toolkit ;;
    pacman) $SUDO pacman -S --needed --noconfirm nvidia-container-toolkit ;;
    *) return 1 ;;
  esac
}
# --- GPU des workers Swarm : les conteneurs FFmpeg tournent sur les nœuds media (lanceur FFmpeg de chaque nœud,
# Docker local) ; c'est sur eux que le toolkit est nécessaire, pas sur le manager. Même démarche que pour ce serveur.
WORKER_GPU_READY=()
worker_gpu_script() {  # script exécuté sur le worker (bash, root par sudo) : toolkit, runtime NVIDIA, redémarrage Docker
  declare -f os_family install_toolkit
  printf 'NV_REPO=%q; OS_RELEASE=/etc/os-release\n' "$NV_REPO"
  cat <<'EOS'
if [ "$(id -u)" = 0 ]; then SUDO=; else SUDO=sudo; fi
FAM=$(os_family); [ "$FAM" != unsupported ] || { echo "distribution non prise en charge pour l'installation automatique"; exit 3; }
command -v nvidia-ctk >/dev/null || install_toolkit "$FAM" || exit 4
command -v nvidia-ctk >/dev/null || exit 4
$SUDO nvidia-ctk runtime configure --runtime=docker >/dev/null && $SUDO systemctl restart docker || exit 5
for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker info --format '{{json .Runtimes}}' | grep -q '"nvidia"'
EOS
}
worker_gpu() {  # worker_gpu USER@HÔTE : détection, puis installation du toolkit (accord demandé) sur le worker
  local w=$1 nv b rc tty=()
  if ! nv=$(wsh_to "$w" 'command -v nvidia-smi >/dev/null && timeout 20 nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -n1' 2>/dev/null) || [ -z "$nv" ]; then
    if wsh_to "$w" 'for d in /sys/bus/pci/devices/*; do [ "$(cat $d/vendor 2>/dev/null)" = 0x10de ] && case "$(cat $d/class 2>/dev/null)" in 0x03*) exit 0;; esac; done; exit 1' 2>/dev/null; then
      warn "$w : carte NVIDIA présente mais pilote absent ou en erreur (nvidia-smi) : transcodage CPU sur ce worker."
      MANUAL+=("GPU NVIDIA du worker $w : installer/réparer le pilote (nvidia-smi doit lister la carte), puis relancer scripts/install.sh --swarm.")
    else ok "$w : aucun GPU NVIDIA : transcodage CPU (libx264)"; fi
    return 0
  fi
  ok "$w : GPU $(printf '%s' "$nv" | sed 's/, / — pilote /')"
  if wsh_to "$w" "command -v nvidia-ctk >/dev/null && docker info --format '{{json .Runtimes}}' | grep -q '\"nvidia\"'" 2>/dev/null; then
    ok "$w : NVIDIA Container Toolkit déjà configuré dans Docker (rien à faire)"; WORKER_GPU_READY+=("$w"); return 0
  fi
  local fix="sur $w : installer nvidia-container-toolkit, sudo nvidia-ctk runtime configure --runtime=docker, sudo systemctl restart docker, puis relancer scripts/install.sh --swarm"
  # sudo sur le worker : sans mot de passe (sudo -n) ou saisi dans une session SSH interactive (-t, terminal requis).
  if ! wsh_to "$w" '[ "$(id -u)" = 0 ] || sudo -n true' >/dev/null 2>&1; then
    [ -t 0 ] && [ -t 1 ] || { warn "$w : toolkit absent, sudo du worker demande un mot de passe (terminal requis) : transcodage CPU."; MANUAL+=("GPU NVIDIA : $fix."); return 0; }
    tty=(-t)
  fi
  if ! confirm_soft "installer/configurer NVIDIA Container Toolkit sur le worker $w (sudo) puis y redémarrer Docker (lanceur FFmpeg, ingest et montage du worker redémarrent) ?"; then
    warn "$w : configuration GPU refusée ou non interactive sans --yes : transcodage CPU sur ce worker."; MANUAL+=("GPU NVIDIA : $fix."); return 0
  fi
  [ ${#tty[@]} = 0 ] || info "$w : mot de passe sudo du worker demandé ci-dessous"
  b=$(worker_gpu_script | base64 -w0)
  "${SSH_AS[@]}" "$SSH_BIN" "${tty[@]}" -o ConnectTimeout=10 "$w" "bash -c \"\$(echo $b | base64 -d)\""; rc=$?
  case $rc in
    0) ok "$w : runtime NVIDIA configuré dans Docker, Docker redémarré"; WORKER_GPU_READY+=("$w") ;;
    3) warn "$w : distribution non prise en charge pour l'installation automatique du toolkit : transcodage CPU."; MANUAL+=("GPU NVIDIA : $fix (documentation NVIDIA).") ;;
    *) warn "$w : installation/configuration du toolkit en échec (code $rc, voir ci-dessus) : transcodage CPU."; MANUAL+=("GPU NVIDIA : $fix.") ;;
  esac
}
swarm_gpu_check() {  # encodage NVENC / analyse OpenCL d'essai par le lanceur FFmpeg d'un worker (conteneur de job réel)
  local w=$1 what=$2 cid res py
  py='import json, os, sys, urllib.request
t = os.environ.get("LAUNCHER_TOKEN") or open(os.environ.get("LAUNCHER_TOKEN_FILE", "/run/secrets/launcher_token")).read().strip()
req = urllib.request.Request("http://127.0.0.1:8090/" + sys.argv[1] + "?refresh=true", headers={"Authorization": "Bearer " + t})
s = json.load(urllib.request.urlopen(req, timeout=120))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))'
  cid=$(wsh_to "$w" "docker ps -q --filter label=com.docker.swarm.service.name=mam_ffmpeg-launcher --filter status=running | head -n1" 2>/dev/null)
  [ -n "$cid" ] || { echo "NON lanceur FFmpeg introuvable sur $w"; return; }
  res=$(wsh_to "$w" "docker exec $cid python -c '$(printf '%s' "$py" | sed "s/'/'\\\\''/g")' $what" 2>/dev/null) || res=""
  echo "${res:-NON vérification impossible (docker service logs mam_ffmpeg-launcher)}"
}
gpu_manual() {  # marche à suivre (affichée tout de suite et rappelée à la fin) quand le GPU n'est pas configuré
  info "$1 Prérequis : pilote fonctionnel (nvidia-smi), nvidia-container-toolkit, sudo nvidia-ctk runtime configure --runtime=docker, sudo systemctl restart docker, puis relancer ce script."
  MANUAL+=("GPU NVIDIA : $1 Prérequis : pilote NVIDIA fonctionnel (nvidia-smi), puis nvidia-container-toolkit, « sudo nvidia-ctk runtime configure --runtime=docker », « sudo systemctl restart docker », et relancer scripts/install.sh (https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).")
}

# Swarm avec workers : FFmpeg ne tourne pas sur ce serveur (manager : données et API) → GPU traité sur chaque worker.
SWARM_HAS_WORKERS=0
if [ -n "$WORKER_OPT" ] || { [ "$MODE_OPT" = swarm ] && grep -qE '^MAM_WORKERS=.+' deploy/swarm/local.override.env 2>/dev/null; }; then
  SWARM_HAS_WORKERS=1
fi
if [ "$GPU_MODE" = off ]; then
  GPU_STATE=off; ok "détection désactivée (--no-gpu) : transcodage CPU, FFMPEG_NVENC=off"
  warn "--no-gpu : la brique Transcription (Whisper) échouera, un GPU NVIDIA détecté est obligatoire."
elif [ "$SWARM_HAS_WORKERS" = 1 ]; then
  ok "Swarm avec worker(s) : FFmpeg tourne sur les workers, GPU et toolkit vérifiés sur chacun d'eux (étape « GPU des workers »)"
elif ! command -v "$NVSMI" >/dev/null; then
  if pci_nvidia; then
    GPU_STATE=nodriver
    warn "carte NVIDIA présente mais nvidia-smi absent (pilote non installé) : poursuite en mode CPU."
    gpu_manual "installer le pilote propriétaire de la distribution (non fait par le script)."
  else ok "aucun GPU NVIDIA détecté : transcodage CPU (libx264)"; fi
elif ! NV_OUT=$(timeout 20 "$NVSMI" --query-gpu=name,driver_version --format=csv,noheader 2>&1) || [ -z "$NV_OUT" ]; then
  GPU_STATE=nodriver
  warn "nvidia-smi en erreur (pilote indisponible ou non chargé : $(printf '%s' "$NV_OUT" | head -n1 | cut -c1-160)) : poursuite en mode CPU."
  gpu_manual "réparer le pilote (nvidia-smi doit lister la carte ; redémarrage souvent nécessaire après une mise à jour du noyau)."
else
  ok "GPU : $(printf '%s' "$NV_OUT" | head -n1 | sed 's/, / — pilote /')"
  if runtime_ready; then
    GPU_STATE=ready; ok "NVIDIA Container Toolkit déjà configuré dans Docker (rien à faire)"
  else
    GPU_STATE=unconfigured
    FAM=$(os_family)
    if [ "$(id -u)" -eq 0 ]; then SUDO=; elif command -v sudo >/dev/null; then SUDO=sudo; else SUDO=NONE; fi
    STACK_UP=$(docker compose ps -q 2>/dev/null | wc -l || echo 0)
    if [ "$FAM" = unsupported ]; then
      warn "distribution non prise en charge pour l'installation automatique du toolkit : configuration GPU inchangée, mode CPU."
      gpu_manual "installer le toolkit selon la documentation NVIDIA pour cette distribution."
    elif [ "$SUDO" = NONE ]; then
      warn "sudo absent (et script non lancé en root) : toolkit non installé, mode CPU."
      gpu_manual "relancer le script avec un compte sudo, ou installer à la main."
    elif [ "$CHECK_ONLY" = 1 ]; then
      info "toolkit absent ou non configuré : il sera installé ($FAM) lors de l'installation."
    elif ! confirm_soft "installer/configurer NVIDIA Container Toolkit ($FAM, sudo) puis redémarrer Docker$([ "$STACK_UP" -gt 0 ] && echo ' (les conteneurs de cette machine redémarrent)') ?"; then
      warn "configuration GPU refusée ou non interactive sans --yes : mode CPU."
      gpu_manual "relancer scripts/install.sh --yes, ou suivre la procédure manuelle."
    else
      if command -v "$NVCTK" >/dev/null; then ok "nvidia-container-toolkit déjà installé"
      elif install_toolkit "$FAM" && command -v "$NVCTK" >/dev/null; then ok "nvidia-container-toolkit installé ($FAM)"
      else FAILED_TK=1; fi
      if [ -n "${FAILED_TK:-}" ]; then
        warn "installation de nvidia-container-toolkit échouée : mode CPU (voir la sortie ci-dessus)."
        gpu_manual "installer le toolkit à la main."
      elif $SUDO "$NVCTK" runtime configure --runtime=docker >/dev/null && $SUDO systemctl restart docker; then
        for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
        if runtime_ready; then GPU_STATE=ready; ok "runtime NVIDIA configuré dans Docker, Docker redémarré"
        else warn "runtime NVIDIA absent de « docker info » après configuration : mode CPU."; gpu_manual "vérifier /etc/docker/daemon.json."; fi
      else
        warn "nvidia-ctk runtime configure / redémarrage de Docker en échec : mode CPU."
        gpu_manual "configurer le runtime à la main."
      fi
    fi
  fi
fi


# --- Docker Swarm : détection et proposition du mode réplicas ----------------------------------------------
# Jamais de bascule silencieuse : --swarm, ou accord en interactif. Avec --yes sans --swarm : Compose.
read -r SW_STATE SW_MANAGER SW_NODES <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}} {{.Swarm.Nodes}}' 2>/dev/null || echo "inactive false 0")"
# --worker : deux nœuds. SSH vérifié d'abord (clé, sans mot de passe) ; cluster créé sur ce serveur s'il n'en a pas.
if [ -n "$WORKER_OPT" ]; then
  for _w in "${WORKERS[@]}"; do
    wsh_to "$_w" true 2>/dev/null || die "--worker : SSH vers $_w impossible sans mot de passe (compte ${SUDO_USER:-$(id -un)}). Installer une clé : ssh-copy-id $_w ; tester : ssh -o BatchMode=yes $_w true"
    ok "worker $_w joignable par SSH (clé)"
  done
  if [ "$SW_STATE" != active ] && [ "$CHECK_ONLY" != 1 ]; then
    whost=${WORKER_OPT#*@}
    wip=$(getent ahostsv4 "$whost" 2>/dev/null | awk 'NR==1 {print $1}'); wip=${wip:-$whost}
    adv=$(ip -4 route get "$wip" 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
    [ -n "$adv" ] || die "--worker : adresse de ce serveur vers $whost introuvable (ip route get $wip)"
    printf '\n  Aucun cluster Swarm sur ce serveur : il sera créé (manager, adresse %s) puis %s le rejoindra.\n' "$adv" "$WORKER_OPT"
    confirm "Initialiser Docker Swarm sur ce serveur (docker swarm init --advertise-addr $adv) ?" \
      || die "--worker : cluster Swarm non créé (refus). Rien n'a été modifié."
    docker swarm init --advertise-addr "$adv" >/dev/null || die "docker swarm init en échec"
    ok "cluster Swarm créé (manager $adv)"
    read -r SW_STATE SW_MANAGER SW_NODES <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}} {{.Swarm.Nodes}}' 2>/dev/null || echo "inactive false 0")"
  fi
fi
MODE=compose
if [ "$SW_STATE" = active ]; then
  if [ "$SW_MANAGER" != true ]; then
    [ "$MODE_OPT" = swarm ] && die "ce nœud Swarm n'est pas un manager : lancer l'installation sur un nœud manager."
    info "nœud worker d'un cluster Swarm : installation Compose (le mode Swarm se lance depuis un nœud manager)."
  elif [ "$MODE_OPT" = swarm ]; then MODE=swarm
  elif [ "$MODE_OPT" = compose ]; then info "cluster Swarm détecté ($SW_NODES nœud(s)) : installation Compose demandée (--compose)."
  elif docker stack ls --format '{{.Name}}' 2>/dev/null | grep -qx mam; then
    die "la pile Swarm « mam » est déjà déployée : relancer avec --swarm pour la mettre à jour (ou --compose après scripts/swarm.sh rm)."
  elif [ "$CHECK_ONLY" = 1 ]; then
    info "cluster Swarm détecté ($SW_NODES nœud(s), manager) : --swarm pour installer Theia en mode Swarm avec réplicas."
  elif [ "$YES" = 1 ] || [ ! -t 0 ]; then
    warn "cluster Swarm détecté ($SW_NODES nœud(s)) : installation Compose. Pour des réplicas (API répartie par le maillage de routage), relancer avec --swarm."
  else
    printf '\n  Cluster Docker Swarm détecté (%s nœud(s), ce nœud est manager).\n' "$SW_NODES"
    printf '  Mode Swarm : API en %s réplicas répartis par le maillage de routage, mises à jour sans coupure,\n' "${REPLICAS_OPT:-2}"
    printf '  secrets Swarm. Mode Compose : une instance de chaque service sur ce serveur.\n'
    r=""; read -r -p "  ?     Installer Theia en mode Swarm avec réplicas ? [o/N] " r
    [[ "$r" =~ ^[oOyY] ]] && MODE=swarm
  fi
elif [ "$MODE_OPT" = swarm ] && [ -n "$HTTPS_OPT" ] && [ "$HTTPS_OPT" != off ] && [ "$CHECK_ONLY" = 0 ]; then
  # Production (Traefik) sans cluster ni worker : Swarm à un nœud créé sur ce serveur, après accord.
  adv=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
  [ -n "$adv" ] || die "production : adresse de ce serveur introuvable (ip route) ; docker swarm init --advertise-addr IP, puis relancer."
  printf '\n  Production (HTTPS par Traefik) : Docker Swarm requis, aucun cluster sur ce serveur (nœud unique, adresse %s).\n' "$adv"
  confirm "Initialiser Docker Swarm sur ce serveur (docker swarm init --advertise-addr $adv) ?" \
    || die "production : cluster Swarm non créé (refus). Rien n'a été modifié."
  docker swarm init --advertise-addr "$adv" >/dev/null || die "docker swarm init en échec"
  ok "cluster Swarm créé (manager $adv)"
  MODE=swarm
  read -r SW_STATE SW_MANAGER SW_NODES <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}} {{.Swarm.Nodes}}' 2>/dev/null || echo "inactive false 0")"
elif [ "$MODE_OPT" = swarm ]; then
  die "--swarm : aucun cluster Swarm actif sur ce nœud (docker swarm init, puis docs/deployment.md)."
fi

if [ "$CHECK_ONLY" = 1 ]; then
  printf '\nPrérequis vérifiés (%d avertissement(s)). Aucune modification faite.\n' "${#WARNINGS[@]}"; exit 0
fi

# =========================================================================================================
step "Stockage des médias (MinIO)"
# Les médias (originaux, proxys, pivots) sont le plus gros volume de Theia. Par défaut dans le volume Docker, donc sur le
# disque de Docker et du système : un disque séparé est détecté et proposé, puis l'espace maximal demandé (proposition :
# 90 % de l'espace libre). Swarm : MinIO tourne sur le nœud « data », celui où le script est lancé.
disk_of() {   # disque physique d'un périphérique (partition → disque ; LVM/LUKS → disque sous-jacent)
  local dev=${1%%\[*}
  lsblk -nrso NAME,TYPE "$dev" 2>/dev/null | awk '$2 == "disk" {print $1; exit}'
}
minio_disks() {   # disques séparés de celui de Docker : POINT_DE_MONTAGE|OCTETS_LIBRES|DISQUE|TYPE (un par ligne)
  if [ -n "${MAM_INSTALL_DISKS+x}" ]; then printf '%s' "$MAM_INSTALL_DISKS" | tr ';' '\n'; return 0; fi  # tests
  local droot target src fs avail d seen=" "
  droot=$(disk_of "$(findmnt -no SOURCE -T "$DOCKER_ROOT" 2>/dev/null)")
  while read -r target src fs avail; do
    case "$target" in /boot*|/efi*|/snap/*|/var/lib/docker*|/run/*|/tmp*) continue ;; esac
    src=${src%%\[*}; d=$(disk_of "$src")
    [ -n "$d" ] && [ "$d" != "$droot" ] || continue
    [ "$(lsblk -dno RM "/dev/$d" 2>/dev/null | tr -d ' ')" != 1 ] || continue          # clé USB, disque amovible
    [[ "$seen" != *" $src "* ]] || continue; seen+="$src "
    [ "${avail:-0}" -ge $((50 * 1024 ** 3)) ] || continue                                # 50 Go libres au moins
    printf '%s|%s|%s|%s\n' "$target" "$avail" "$d" "$fs"
  done < <(findmnt -rn -b -o TARGET,SOURCE,FSTYPE,AVAIL -t ext4,xfs,btrfs,f2fs 2>/dev/null)
  return 0
}
avail_bytes() { local p=$1; while [ ! -d "$p" ]; do p=$(dirname "$p"); done; df -B1 --output=avail "$p" | tail -n1 | tr -d ' '; }
gib() { echo $(( $1 / 1024 ** 3 )); }
root_do() {   # mkdir, chown, cp, find, du : sans sudo si les droits suffisent, sinon par sudo (dossiers de root)
  "$@" 2>/dev/null && return 0
  [ "$(id -u)" != 0 ] && command -v sudo >/dev/null || return 1
  sudo "$@"
}
if [ "$MODE" = swarm ]; then MINIO_ENV_FILE=deploy/swarm/local.override.env; MINIO_SET_FILE=deploy/swarm/mam.env
else MINIO_ENV_FILE=$ENV_FILE; MINIO_SET_FILE=$ENV_FILE; fi
MINIO_CUR_DIR=$(grep -m1 '^MINIO_DATA_DIR=' "$MINIO_ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)
MINIO_DIR=$MINIO_CUR_DIR
INTERACTIVE=0; [ "$YES" = 0 ] && [ -t 0 ] && INTERACTIVE=1
if [ -n "$MINIO_DIR_OPT" ]; then
  [ "$MINIO_DIR_OPT" = docker ] && MINIO_DIR= || MINIO_DIR=$MINIO_DIR_OPT
elif [ -z "$MINIO_CUR_DIR" ]; then
  mapfile -t DISKS < <(minio_disks)
  if [ ${#DISKS[@]} -eq 0 ]; then
    info "aucun disque séparé de celui de Docker ($DOCKER_ROOT) : médias dans le volume Docker"
  elif [ "$INTERACTIVE" = 1 ]; then
    printf '\n  Disque(s) séparé(s) de celui de Docker et du système, pour les médias (originaux, proxys, pivots) :\n'
    for i in "${!DISKS[@]}"; do
      IFS='|' read -r t a d f <<< "${DISKS[$i]}"
      printf '    %d) %-32s %6s Go libres  (disque %s, %s)\n' $((i + 1)) "$t" "$(gib "$a")" "$d" "$f"
    done
    while :; do
      r=""; read -r -p "  ?     Mettre les médias MinIO sur l'un d'eux ? numéro, ou Entrée pour le volume Docker : " r
      [ -z "$r" ] && break
      if [[ "$r" =~ ^[0-9]+$ ]] && [ "$r" -ge 1 ] && [ "$r" -le ${#DISKS[@]} ]; then
        t=${DISKS[$((r - 1))]%%|*}; MINIO_DIR="${t%/}/theia-minio"; break
      fi
      printf '  ..    choix invalide (1 à %d, ou Entrée)\n' ${#DISKS[@]}
    done
  else
    for x in "${DISKS[@]}"; do IFS='|' read -r t a d f <<< "$x"
      info "disque séparé détecté : $t ($(gib "$a") Go libres, disque $d) ; --minio-dir ${t%/}/theia-minio pour y placer les médias"
    done
  fi
fi
[ -z "$MINIO_DIR" ] || minio_dir_ok "$MINIO_DIR" || die "MINIO_DATA_DIR invalide ($MINIO_DIR) : chemin absolu attendu."
case "$MINIO_DIR/" in "${DOCKER_ROOT%/}"/*) die "--minio-dir : choisir un dossier hors de $DOCKER_ROOT" ;; esac

# Changement de dossier : médias existants copiés (MinIO arrêté), ancien emplacement conservé.
if [ "$MINIO_DIR" != "$MINIO_CUR_DIR" ]; then
  if [ -n "$MINIO_CUR_DIR" ]; then OLD_SRC=$MINIO_CUR_DIR
  else OLD_SRC=$(docker volume inspect mam_miniodata --format '{{.Mountpoint}}' 2>/dev/null || true); fi
  if [ -n "$MINIO_DIR" ]; then
    root_do mkdir -p "$MINIO_DIR" || die "impossible de créer $MINIO_DIR"
    [ -z "$(root_do find "$MINIO_DIR" -mindepth 1 -maxdepth 1 2>/dev/null | head -n1)" ] \
      || [ -z "$OLD_SRC" ] || [ -z "$(root_do find "$OLD_SRC" -mindepth 1 -maxdepth 1 2>/dev/null | head -n1)" ] \
      || die "$MINIO_DIR n'est pas vide et des médias existent déjà ($OLD_SRC) : choisir un dossier vide."
  fi
  if [ -n "$OLD_SRC" ] && [ -n "$(root_do find "$OLD_SRC" -mindepth 1 -maxdepth 1 2>/dev/null | head -n1)" ]; then
    DST=${MINIO_DIR:-$(docker volume inspect mam_miniodata --format '{{.Mountpoint}}' 2>/dev/null)}
    [ -n "$DST" ] || die "volume mam_miniodata introuvable : retour au volume Docker impossible sans lui."
    USED=$(root_do du -sb "$OLD_SRC" | cut -f1)
    [ "$(avail_bytes "$DST")" -gt $((USED + 1024 ** 3)) ] || die "pas assez de place dans $DST pour $(gib "$USED") Go de médias."
    confirm "Copier les médias ($(( USED / 1024 ** 2 )) Mo) de $OLD_SRC vers $DST ? MinIO est arrêté pendant la copie ; l'ancien emplacement est conservé."
    if [ "$MODE" = swarm ]; then
      docker service scale -d mam_minio=0 >/dev/null 2>&1 || true
      for _ in $(seq 60); do docker ps -q -f name='^mam_minio\.' | grep -q . || break; sleep 1; done
    else docker compose stop minio >/dev/null 2>&1 || true; fi
    root_do cp -a "$OLD_SRC/." "$DST/" || die "copie des médias échouée : rien n'est changé (MinIO repart sur $OLD_SRC au démarrage)."
    [ "$(root_do find "$OLD_SRC" | wc -l)" = "$(root_do find "$DST" | wc -l)" ] || die "copie incomplète vers $DST : vérifier puis relancer."
    ok "médias copiés vers $DST ($(( USED / 1024 ** 2 )) Mo) ; ancien emplacement conservé : $OLD_SRC"
    [ -n "$MINIO_CUR_DIR" ] || MANUAL+=("Médias MinIO déplacés vers $MINIO_DIR : après vérification, l'ancien volume peut être supprimé (docker volume rm mam_miniodata).")
  fi
fi
if [ -n "$MINIO_DIR" ]; then
  root_do mkdir -p "$MINIO_DIR" && root_do chown -R "$MINIO_UID:$MINIO_UID" "$MINIO_DIR" \
    || die "impossible de préparer $MINIO_DIR (propriétaire $MINIO_UID, utilisateur de MinIO)"
  ok "médias MinIO : $MINIO_DIR ($(gib "$(avail_bytes "$MINIO_DIR")") Go libres)"
else ok "médias MinIO : volume Docker (sous $DOCKER_ROOT, $(gib "$(avail_bytes "$DOCKER_ROOT")") Go libres)"; fi

# Espace maximal : option > réponse > valeur en place (proposition au premier passage : 90 % de l'espace libre).
MINIO_FREE=$(avail_bytes "${MINIO_DIR:-$DOCKER_ROOT}")
MINIO_CUR_MAX=$(grep -m1 '^MINIO_MAX_SIZE=' "$MINIO_SET_FILE" 2>/dev/null | cut -d= -f2- || true)
MINIO_MAX=${MINIO_MAX_OPT:-$MINIO_CUR_MAX}
if [ -z "$MINIO_MAX_OPT" ] && [ "$INTERACTIVE" = 1 ]; then
  sugg=${MINIO_CUR_MAX:-$(( MINIO_FREE * 9 / 10 / 1024 ** 3 ))g}; [ "$sugg" != 0g ] || sugg=0
  while :; do
    r=""; read -r -p "  ?     Espace maximal des médias, ex. 500g ou 2t ; 0 = sans limite ($(gib "$MINIO_FREE") Go libres) [$sugg] : " r
    r=${r:-$sugg}; r=${r,,}
    [[ "$r" =~ $MINIO_MAX_RE ]] && { MINIO_MAX=$r; break; }
    printf '  ..    valeur invalide, recommencer (Entrée : %s)\n' "$sugg"
  done
fi
MINIO_MAX=${MINIO_MAX:-0}
if [ "$MINIO_MAX" != "$MINIO_CUR_MAX" ]; then
  [ -n "${SET_VALUES[MINIO_MAX_SIZE]+x}" ] || SET_KEYS+=(MINIO_MAX_SIZE); SET_VALUES[MINIO_MAX_SIZE]=$MINIO_MAX
fi
if [ "$MINIO_MAX" = 0 ]; then
  warn "médias MinIO sans limite d'espace : le disque peut se remplir (--minio-max-size 500g, ou relancer le script)."
else
  n=${MINIO_MAX%[gt]}; [ "${MINIO_MAX: -1}" = t ] && n=$((n * 1024)); mx=$((n * 1024 ** 3))
  ok "espace maximal des médias : $MINIO_MAX (alerte Grafana à 80 %)"
  [ "$mx" -le "$MINIO_FREE" ] || warn "espace maximal ($MINIO_MAX) supérieur à l'espace libre ($(gib "$MINIO_FREE") Go) : le disque se remplira avant la limite."
fi

# Administrateur Grafana. Mot de passe : fichier secrets/grafana_admin_password (dossier 0700 non versionné, fichier
# 0644 lisible par l'uid 472 de Grafana dans le conteneur), lu par Grafana via GF_SECURITY_ADMIN_PASSWORD__FILE ;
# jamais dans .env, en argument de commande, dans la sortie du script ni dans l'environnement des conteneurs.
# Grafana n'applique ce compte qu'à sa PREMIÈRE initialisation : sur une installation existante, le changement
# passe par son API (anciens identifiants), après confirmation, et seulement avec --reset-grafana-credentials ou
# une réponse explicite.
GF_SECRET=secrets/grafana_admin_password
GF_APPLY=0 GF_OLD_USER= GF_OLD_PASS= GF_NEW_PASS=
gf_pass_ok() {  # 12 à 128 caractères, sans caractère de contrôle (retour à la ligne, tabulation…)
  [ ${#1} -ge 12 ] && [ ${#1} -le 128 ] && ! [[ "$1" =~ [[:cntrl:]] ]]
}
gf_write_secret() {  # gf_write_secret MOT_DE_PASSE : écriture atomique, droits restreints
  local tmp
  (umask 077; mkdir -p secrets); chmod 700 secrets
  tmp=$(mktemp secrets/.grafana.XXXXXX)
  printf '%s' "$1" >"$tmp"; chmod 644 "$tmp"; mv "$tmp" "$GF_SECRET"
}
cred_ask() {  # cred_ask QUI DÉFAUT NOM_OPTION FICHIER_OPTION OPTION_FICHIER : nom et mot de passe (CRED_USER, CRED_PASS) ;
  # QUI : « de l'administrateur Grafana », « de l'utilisateur du tableau de bord Traefik »… ; renvoie 1 sans saisie possible
  local who=$1 def=$2 u=$3 file=$4 opt=$5 p1 p2 i
  if [ -n "$file" ]; then
    IFS= read -r CRED_PASS <"$file" || true
    gf_pass_ok "$CRED_PASS" || die "$opt : mot de passe de 12 à 128 caractères attendu, sans caractère de contrôle."
    CRED_USER=${u:-$def}; return 0
  fi
  [ -t 0 ] || return 1
  if [ -z "$u" ]; then
    for i in 1 2 3; do
      read -r -p "  ?     Nom $who [$def] : " u; u=${u:-$def}
      gf_user_ok "$u" && break
      printf '        1 à 64 caractères : lettres, chiffres, . _ @ -\n'; u=
    done
    [ -n "$u" ] || die "nom $who invalide."
  fi
  CRED_USER=$u
  for i in 1 2 3; do
    read -r -s -p "  ?     Mot de passe de $u (12 caractères min., saisie masquée) : " p1; printf '\n'
    if ! gf_pass_ok "$p1"; then printf '        12 à 128 caractères, sans caractère de contrôle.\n'; continue; fi
    read -r -s -p "  ?     Confirmer le mot de passe : " p2; printf '\n'
    [ "$p1" = "$p2" ] && { CRED_PASS=$p1; p1= p2=; return 0; }
    printf '        Les deux saisies diffèrent.\n'
  done
  p1= p2=
  die "mot de passe $who non confirmé après 3 essais : rien n'a été modifié."
}
gf_ask() {  # demande nom et mot de passe (GF_NEW_USER, GF_NEW_PASS) ; renvoie 1 sans saisie possible
  cred_ask "de l'administrateur Grafana" "$1" "${GF_USER_OPT:-}" "$GF_PASS_FILE" --grafana-password-file || return 1
  GF_NEW_USER=$CRED_USER GF_NEW_PASS=$CRED_PASS CRED_PASS=
}
# Tableau de bord Traefik (production) : utilisateur mémorisé par swarm.sh (TRAEFIK_DASHBOARD_USER, prod.override.env),
# mot de passe dans secrets/traefik_dashboard_password (0600, lisible par l'administrateur seulement ; secret Swarm :
# empreinte htpasswd). Appliqué juste avant le déploiement (« swarm.sh dashboard-password --keep »).
TF_SECRET=secrets/traefik_dashboard_password
tf_write_secret() {  # tf_write_secret MOT_DE_PASSE : écriture atomique, 0600
  local tmp
  (umask 077; mkdir -p secrets); chmod 700 secrets
  tmp=$(umask 077; mktemp secrets/.traefik.XXXXXX)
  printf '%s' "$1" >"$tmp"; chmod 600 "$tmp"; mv "$tmp" "$TF_SECRET"
}
gf_swarm_apply() {  # gf_swarm_apply NOM : compte de $GF_SECRET appliqué au Grafana déployé (Swarm, nœud data = ici)
  local new=$1 pass cid i url u login="" email esc
  url="http://127.0.0.1:$(grep -h '^GRAFANA_PORT=' deploy/swarm/local.override.env deploy/swarm/local.env 2>/dev/null | head -n1 | cut -d= -f2)"
  [ "$url" != "http://127.0.0.1:" ] || url=http://127.0.0.1:3000
  [ -z "${PROD_GRAFANA_HOST:-}" ] || url=https://$PROD_GRAFANA_HOST   # production : par Traefik (APP_CURL : ce serveur)
  pass=$(cat "$GF_SECRET")
  for i in $(seq 1 "${MAM_GRAFANA_WAIT:-30}"); do
    cid=$(docker ps -q --filter name=mam_grafana --filter status=running | head -n1)
    [ -n "$cid" ] && curl -fsS -m 5 "${APP_CURL[@]}" "$url/api/health" >/dev/null 2>&1 && break
    cid=; sleep "${MAM_DEPLOY_POLL:-4}"
  done
  if [ -z "$cid" ]; then
    warn "Grafana non joignable : compte non appliqué. Plus tard : scripts/install.sh --swarm --reset-grafana-credentials --no-build"
    pass=; return 0
  fi
  if ! printf '%s\n' "$pass" | docker exec -i "$cid" grafana cli admin reset-admin-password --password-from-stdin >/dev/null 2>&1; then
    warn "mot de passe Grafana non appliqué (grafana cli) : docker exec -i $cid grafana cli admin reset-admin-password --password-from-stdin"
    pass=; return 0
  fi
  ok "mot de passe de l'administrateur Grafana appliqué"
  # Nom : identifiant actuel retrouvé avec le nouveau mot de passe (identifiants passés à curl par l'entrée standard).
  esc=${pass//\\/\\\\}; esc=${esc//\"/\\\"}
  for u in "$new" "$GF_SWARM_OLD_USER" admin; do
    login=$(printf 'user = "%s:%s"\n' "${u//\"/\\\"}" "$esc" | curl -fsS -m 5 "${APP_CURL[@]}" -K - "$url/api/user" 2>/dev/null \
      | sed -n 's/.*"login":"\([^"]*\)".*/\1/p') && [ -n "$login" ] && break
  done
  if [ -z "$login" ]; then warn "connexion Grafana impossible après changement du mot de passe : vérifier dans l'interface."
  elif [ "$login" != "$new" ]; then
    email=$(printf 'user = "%s:%s"\n' "$login" "$esc" | curl -fsS -m 5 "${APP_CURL[@]}" -K - "$url/api/user" 2>/dev/null | sed -n 's/.*"email":"\([^"]*\)".*/\1/p' || true)
    if printf 'user = "%s:%s"\n' "$login" "$esc" | curl -fsS -m 5 "${APP_CURL[@]}" -K - -X PUT -H 'Content-Type: application/json' \
         --data "{\"login\":\"$new\",\"name\":\"$new\",\"email\":\"${email:-$new@localhost}\"}" "$url/api/user" >/dev/null 2>&1
    then ok "administrateur Grafana renommé : $login → $new"
    else warn "nom Grafana inchangé ($login) : le renommer dans Grafana (Profil)."; fi
  fi
  pass= esc=
}
swarm_install() {
  local env_file=deploy/swarm/local.override.env sw="scripts/swarm.sh"
  # Port HTTP : option ou réponse > valeur précédente des réglages du cluster (liens et vérifications ci-dessous).
  [ -n "$API_PORT" ] || API_PORT=$(grep -m1 '^MAM_HTTP_PORT=[0-9]\{1,5\}$' "$env_file" 2>/dev/null | cut -d= -f2- || true)
  step "Installation en mode Docker Swarm (pile « mam », réplicas)"
  # Environnement : local (HTTP direct) ou production (HTTPS par Traefik). Option ou réponse à la première question
  # du script > choix précédent > local.
  local deploy_env prev_deploy pe=deploy/swarm/production.env
  prev_deploy=$(grep -h '^MAM_INSTALL_DEPLOY=' "$env_file" 2>/dev/null | tail -n1 | cut -d= -f2- || true)
  [ "$prev_deploy" = prod ] || prev_deploy=local
  case "$HTTPS_OPT" in
    off) deploy_env=local ;;
    "") deploy_env=""; [ -z "$GRAFANA_HOST_OPT$TLS_CERT_OPT$HTTPS_IP_OPT" ] || deploy_env=prod ;;
    *) deploy_env=prod ;;
  esac
  deploy_env=${deploy_env:-$prev_deploy}
  local mam_host="" gf_host="" host_ips="" app_url="http://127.0.0.1:${API_PORT:-8000}" verify_urls=()
  APP_CURL=()
  if [ "$deploy_env" = prod ]; then
    step "HTTPS par Traefik (production)"
    local old_mh old_gh old_ips="" ips_known=0
    # Choix d'accès par IP connu seulement d'un production.env déjà en place (l'exemple porte MAM_HOST_IPS vide).
    if [ -f "$pe" ] && grep -q '^MAM_HOST_IPS=' "$pe"; then ips_known=1; old_ips=$(grep -m1 '^MAM_HOST_IPS=' "$pe" | cut -d= -f2-); fi
    [ -f "$pe" ] || { cp deploy/swarm/production.env.example "$pe"; ok "$pe créé (hôtes, ressources de production)"; }
    old_mh=$(grep -m1 '^MAM_HOST=' "$pe" | cut -d= -f2- || true); old_gh=$(grep -m1 '^GRAFANA_HOST=' "$pe" | cut -d= -f2- || true)
    [[ "$old_mh" != *example.org ]] || old_mh=""
    mam_host=$HTTPS_OPT
    mam_host=${mam_host:-$old_mh}
    is_host "$mam_host" || die "nom HTTPS de Theia inconnu : relancer avec --https NOM (ex. --https mam.lan), nom pointant vers ce serveur."
    # Grafana : option > valeur précédente (sauf exemple ou dérivée de l'ancien nom) > grafana.NOM.
    gf_host=$GRAFANA_HOST_OPT
    if [ -z "$gf_host" ]; then
      if is_host "$old_gh" && [[ "$old_gh" != *example.org ]] && [ "$old_gh" != "grafana.$old_mh" ]; then gf_host=$old_gh
      else gf_host=grafana.$mam_host; fi
    fi
    # Accès aussi par adresse IP : option ou réponse > choix précédent > auto (adresse du manager).
    local self_ip; self_ip=$(docker info --format '{{.Swarm.NodeAddr}}' 2>/dev/null || true)
    is_ip "$self_ip" || self_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
    case "$HTTPS_IP_OPT" in
      off) host_ips="" ;;
      auto) host_ips=$self_ip ;;
      ?*) host_ips=$HTTPS_IP_OPT ;;
      "") if [ "$ips_known" = 1 ]; then host_ips=$old_ips; else host_ips=$self_ip; fi ;;
    esac
    [ -z "$host_ips" ] || ip_list_ok "$host_ips" || die "adresse IP du manager introuvable : préciser --https-ip IP (ou --https-ip off)"
    file_set "$pe" MAM_HOST "$mam_host"; file_set "$pe" GRAFANA_HOST "$gf_host"
    file_set "$pe" GRAFANA_PUBLIC_URL "https://$gf_host"; file_set "$pe" MAM_HOST_IPS "$host_ips"
    ok "Theia : https://$mam_host ; Grafana : https://$gf_host (Traefik sur ce manager, ports 80 → 443)"
    if [ -n "$host_ips" ]; then ok "accès aussi par adresse IP : https://${host_ips//,/, https://} (Grafana : port 3000)"
    else ok "accès par le nom seulement (adresse IP : --https-ip auto)"; fi
    if ! docker service ls -q --filter name=mam_traefik 2>/dev/null | grep -q .; then
      local pt; for pt in 80 443; do
        ! { command -v ss >/dev/null && port_busy "$pt"; } || die "port $pt déjà utilisé sur ce serveur : Traefik ne pourra pas démarrer (ss -ltnp \"sport = :$pt\")."
      done
    fi
    if [ -n "$host_ips" ] && ! docker service ls -q --filter name=mam_traefik 2>/dev/null | grep -q . && command -v ss >/dev/null; then
      # 3000 : Grafana local de la pile (libéré par le passage en production) ; 8443 : tableau de bord de Traefik.
      if ! docker service ls -q --filter name=mam_grafana 2>/dev/null | grep -q . && port_busy 3000; then
        die "port 3000 déjà utilisé sur ce serveur : Grafana par adresse IP impossible (--https-ip off, ou libérer le port)."
      fi
      ! port_busy 8443 || die "port 8443 déjà utilisé sur ce serveur : tableau de bord Traefik par adresse IP impossible (--https-ip off, ou libérer le port)."
    fi
    local ip_mh; ip_mh=$(getent ahostsv4 "$mam_host" 2>/dev/null | awk 'NR==1 {print $1}' || true)
    if [ -z "$ip_mh" ]; then
      MANUAL+=("DNS : faire pointer $mam_host, $gf_host et traefik.$mam_host vers ce serveur (DNS local, ou /etc/hosts des postes : « ${self_ip:-<IP du manager>} $mam_host $gf_host traefik.$mam_host »)${host_ips:+ ; en attendant : https://${host_ips%%,*}}.")
    elif ! ip -4 -o addr show 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' | grep -qxF "$ip_mh" && [ "$ip_mh" != 127.0.0.1 ]; then
      warn "$mam_host résout vers $ip_mh, qui n'est pas une adresse de ce serveur (Traefik écoute ici)."
    fi
    # Vérifications locales : Traefik interrogé sur ce serveur sous le nom servi. Lien local (127.0.0.1) : le
    # certificat (auto-signé le plus souvent) n'y est pas vérifié ; scripts/swarm.sh verify le vérifie, lui.
    app_url=https://$mam_host
    APP_CURL=(-k --resolve "$mam_host:443:127.0.0.1" --resolve "$gf_host:443:127.0.0.1")
    PROD_GRAFANA_HOST=$gf_host
    local hip; for hip in ${host_ips//,/ }; do verify_urls+=("https://$hip"); done
  fi
  # Données Compose en service : la migration (sauvegarde, arrêt) est une décision explicite, jamais automatique.
  if docker ps -q --filter label=com.docker.compose.project=mam | grep -q .; then
    die "la pile Compose « mam » tourne encore. Migration (docs/deployment.md, chapitre 6) : scripts/backup.sh --with-media, \
puis docker compose down (sans -v : volumes conservés), puis relancer scripts/install.sh --swarm (secrets repris du .env)."
  fi
  # Administrateur Grafana : demandé AVANT tout le reste (adhésion, images, déploiement), comme en Compose. Mot de passe
  # dans $GF_SECRET (repris par « swarm.sh secrets »), jamais en argument ni dans la sortie. Grafana n'applique le
  # compte qu'à sa première initialisation : un changement sur une installation existante est appliqué après le
  # déploiement (mot de passe par « grafana cli », nom par son API).
  local gf_user gf_change=0; gf_user=$(grep -h '^GRAFANA_ADMIN_USER=' "$env_file" 2>/dev/null | cut -d= -f2- || true)
  GF_SWARM_APPLY=0 GF_SWARM_OLD_USER=${gf_user:-admin}
  if [ "$WITH_MON" = 1 ]; then
    step "Administrateur Grafana"
    if ! docker secret inspect mam_grafana_admin_password >/dev/null 2>&1 && [ ! -s "$GF_SECRET" ]; then
      gf_change=1                                                      # première installation
    elif [ "$GF_RESET" = 1 ] || [ -n "$GF_PASS_FILE" ] || [ -n "$GF_USER_OPT" ]; then
      gf_change=1; GF_SWARM_APPLY=1
    elif [ -t 0 ] && [ "$YES" = 0 ]; then
      info "Grafana : administrateur « ${gf_user:-admin} » déjà défini."
      if confirm_soft "définir un nouveau nom ou mot de passe pour l'administrateur Grafana ?"; then gf_change=1; GF_SWARM_APPLY=1; fi
    fi
    if [ "$gf_change" = 1 ]; then
      if gf_ask "${GF_USER_OPT:-${gf_user:-admin}}"; then
        gf_user=$GF_NEW_USER; gf_write_secret "$GF_NEW_PASS"; GF_NEW_PASS=
        ok "administrateur Grafana : $gf_user (mot de passe saisi, non affiché)"
      else
        gf_user=${GF_USER_OPT:-${gf_user:-admin}}; gf_write_secret "$(rand_secret)"
        ok "administrateur Grafana : $gf_user, mot de passe aléatoire (sans terminal ; lisible dans $GF_SECRET)"
      fi
      [ "$GF_SWARM_APPLY" = 0 ] || info "appliqué à Grafana après le déploiement."
    else
      ok "administrateur Grafana « ${gf_user:-admin} » conservé (changer : --reset-grafana-credentials)"
    fi
  fi
  # Tableau de bord Traefik (production) : demandé comme Grafana, appliqué juste avant le déploiement.
  local tf_user="" tf_change=0 tf_secret=""
  if [ "$deploy_env" = prod ]; then
    step "Tableau de bord Traefik"
    tf_user=$(grep -h '^TRAEFIK_DASHBOARD_USER=' "$pe" deploy/swarm/prod.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)
    tf_secret=$(grep -h '^MAM_SECRET_TRAEFIK_USERS=' deploy/swarm/prod.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)
    if ! docker secret inspect "${tf_secret:-mam_traefik_users}" >/dev/null 2>&1 && [ ! -s "$TF_SECRET" ]; then
      tf_change=1                                                      # première installation en production
    elif [ "$TF_RESET" = 1 ] || [ -n "$TF_PASS_FILE" ] || [ -n "$TF_USER_OPT" ]; then
      tf_change=1
    elif [ -t 0 ] && [ "$YES" = 0 ]; then
      info "Traefik : utilisateur « ${tf_user:-admin} » du tableau de bord déjà défini."
      if confirm_soft "définir un nouveau nom ou mot de passe pour le tableau de bord Traefik ?"; then tf_change=1; fi
    fi
    if [ "$tf_change" = 1 ]; then
      if cred_ask "de l'utilisateur du tableau de bord Traefik" "${TF_USER_OPT:-${tf_user:-admin}}" "$TF_USER_OPT" \
           "$TF_PASS_FILE" --traefik-password-file; then
        tf_user=$CRED_USER; tf_write_secret "$CRED_PASS"; CRED_PASS=
        ok "tableau de bord Traefik : $tf_user (mot de passe saisi, non affiché)"
      else
        tf_user=${TF_USER_OPT:-${tf_user:-admin}}; tf_write_secret "$(rand_secret)"
        ok "tableau de bord Traefik : $tf_user, mot de passe aléatoire (sans terminal ; lisible dans $TF_SECRET)"
      fi
      info "appliqué au déploiement."
    else
      ok "tableau de bord Traefik « ${tf_user:-admin} » conservé (changer : --reset-traefik-credentials)"
    fi
  fi
  # Placement : « data » (PostgreSQL, MinIO…), « app » (API, indexer, search-sync), « media » (FFmpeg : un ou plusieurs
  # nœuds), « ingest » (ingest SRT et proxys en direct : un nœud media).
  local data app media ingest self wlist
  self=$(docker node inspect self --format '{{.Description.Hostname}}')
  wlist=$(grep -h '^MAM_WORKERS=' "$env_file" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)
  [ -z "$WORKER_OPT" ] || wlist="${WORKERS[*]}"
  local wcpus="" wmem=""
  if [ -n "$WORKER_OPT" ]; then
    local w wnode wnodes=() c g wgid="" first=1
    for w in "${WORKERS[@]}"; do
      if [ $first = 1 ]; then step "Worker $w (transcodage FFmpeg, ingest SRT)"; else step "Worker $w (transcodage FFmpeg)"; fi
      wnode=$("$sw" join "$w" | tail -n1) || die "rattachement du worker $w en échec (voir ci-dessus)"
      if [ $first = 1 ]; then "$sw" label "$wnode" ingest >/dev/null; ok "worker « $wnode » dans le cluster : FFmpeg et ingest (media, ingest)"
      else "$sw" unlabel "$wnode" ingest >/dev/null; ok "worker « $wnode » dans le cluster : FFmpeg (media)"; fi
      wnodes+=("$wnode")
      # CPU par conteneur FFmpeg : un seul réglage pour tous les workers → calculé sur le plus petit.
      c=$(wsh_to "$w" nproc 2>/dev/null || true)
      if [[ "$c" =~ ^[0-9]+$ ]]; then { [ -z "$wcpus" ] || [ "$c" -lt "$wcpus" ]; } && wcpus=$c; fi
      [ $first = 1 ] && wmem=$(wsh "awk '/MemTotal/ {print int(\$2/1024)}' /proc/meminfo" 2>/dev/null || true)
      # Groupe du socket Docker du worker : le lanceur FFmpeg (seul service à l'utiliser) tourne sur les workers,
      # jamais sur le manager, dont le groupe « docker » peut porter un autre numéro (Permission denied sinon).
      g=$(wsh_to "$w" "stat -c %g /var/run/docker.sock" 2>/dev/null || true)
      [[ "$g" =~ ^[0-9]+$ ]] || die "$w : groupe du socket Docker illisible (stat -c %g /var/run/docker.sock)"
      if [ -z "$wgid" ]; then wgid=$g
      elif [ "$g" != "$wgid" ]; then
        die "groupe du socket Docker différent selon les workers ($wgid, $g sur $w) : le lanceur FFmpeg n'a qu'un groupe. Aligner (sur $w : sudo groupmod -g $wgid docker && sudo systemctl restart docker), puis relancer."
      fi
      first=0
    done
    if [ "$wgid" != "$SOCK_GID" ]; then ok "lanceur FFmpeg : groupe du socket Docker des workers ($wgid ; manager : $SOCK_GID)"; fi
    SOCK_GID=$wgid
    "$sw" label "$self" data app >/dev/null
    if docker node inspect self --format '{{json .Spec.Labels}}' | grep -qE '"mam\.(media|ingest)":"true"'; then
      # FFmpeg et l'ingest quittent le manager : leurs volumes locaux (travail FFmpeg, enregistrements d'ingest en
      # attente d'envoi) restent sur le manager. Les jobs sont repris par la file ; un enregistrement en cours est perdu.
      printf '\n  Le transcodage (conteneurs FFmpeg) et l'\''ingest SRT vont passer de ce serveur au(x) worker(s) %s.\n' "${wnodes[*]}"
      printf '  Un enregistrement SRT en cours serait interrompu ; les jobs FFmpeg en cours sont repris par la file.\n'
      confirm "Déplacer le transcodage et l'ingest sur le(s) worker(s) ?" || die "worker(s) rattaché(s) mais rien déplacé (refus) : relancer plus tard."
      "$sw" unlabel "$self" media ingest >/dev/null
    fi
    ok "manager « $self » : données, API et indexation (data, app) · FFmpeg sur ${wnodes[*]} · ingest SRT sur ${wnodes[0]}"
    [ -z "$wcpus" ] || info "workers : $wcpus CPU au moins (capacité FFmpeg calculée sur le plus petit worker)"
  fi
  data=$(docker node ls -q --filter node.label=mam.data=true 2>/dev/null | grep -c . || true)
  app=$(docker node ls -q --filter node.label=mam.app=true 2>/dev/null | grep -c . || true)
  media=$(docker node ls -q --filter node.label=mam.media=true 2>/dev/null | grep -c . || true)
  ingest=$(docker node ls -q --filter node.label=mam.ingest=true 2>/dev/null | grep -c . || true)
  if [ "${data:-0}" = 0 ] || [ "${app:-0}" = 0 ] || [ "${media:-0}" = 0 ]; then
    if [ "${SW_NODES:-0}" -le 1 ]; then
      "$sw" label "$self" data app media ingest
      ok "nœud unique étiqueté data, app, media et ingest"; ingest=1
    else
      die "cluster de $SW_NODES nœuds sans étiquettes complètes : relancer avec --worker USER@HÔTE (un --worker par worker) ;
  sinon étiqueter à la main puis relancer :
  scripts/swarm.sh label <NŒUD_DONNÉES> data app ; scripts/swarm.sh label <NŒUD_FFMPEG> media [ingest]
  (nœuds : $(docker node ls --format '{{.Hostname}}' | tr '\n' ' '))"
    fi
  else ok "étiquettes de placement présentes (data : $data, app : $app, media : $media, ingest : $ingest)"; fi
  if [ "${ingest:-0}" = 0 ] && [ "${media:-0}" = 1 ]; then
    # Installation antérieure à l'étiquette « ingest » : l'ingest restait sur l'unique nœud media.
    local m; m=$(docker node ls --filter node.label=mam.media=true --format '{{.Hostname}}')
    "$sw" label "$m" ingest >/dev/null; ingest=1
    ok "ingest SRT : nœud « $m » (étiquette mam.ingest ajoutée, placement inchangé)"
  fi
  [ "${ingest:-0}" = 1 ] || die "$ingest nœuds étiquetés ingest : un seul attendu, porteur aussi de media (scripts/swarm.sh unlabel <NŒUD> ingest)"
  [ -f deploy/swarm/mam.env ] || { cp deploy/swarm/mam.env.example deploy/swarm/mam.env; ok "deploy/swarm/mam.env créé (réglages non secrets)"; }
  apply_settings deploy/swarm/mam.env
  # Swagger (/docs) et adresse SRT annoncée : option ou réponse aux questions du lancement.
  file_set deploy/swarm/mam.env API_DOCS_ENABLED "$([ "$WITH_SWAGGER" = 1 ] && echo true || echo false)"
  if [ -n "$PUBLIC_HOST" ]; then file_set deploy/swarm/mam.env INGEST_PUBLIC_HOST "$PUBLIC_HOST"
  elif [ "$PUBLIC_HOST_CLEAR" = 1 ]; then file_set deploy/swarm/mam.env INGEST_PUBLIC_HOST ""; fi
  # Workers : les ports SRT sont publiés sur le premier worker ; adresse affichée aux émetteurs = la sienne
  # (--public-host l'emporte ; une valeur déjà renseignée dans mam.env est conservée).
  if [ -n "$WORKER_OPT" ] && grep -q '^INGEST_PUBLIC_HOST=$' deploy/swarm/mam.env; then
    local pub=${PUBLIC_HOST:-${WORKER_OPT#*@}}
    if ! is_ip "$pub" && [ -z "$PUBLIC_HOST" ]; then pub=$(wsh "hostname -I" 2>/dev/null | awk '{print $1}'); fi
    if [ -n "$pub" ]; then sed -i "s|^INGEST_PUBLIC_HOST=$|INGEST_PUBLIC_HOST=$pub|" deploy/swarm/mam.env
      ok "ingest SRT : adresse annoncée aux émetteurs $pub (worker)"; fi
  fi
  # Ingest MXL, comme en Compose : option > choix mémorisé (réglages du cluster, sinon .env d'une installation Compose
  # migrée) > défaut : activé avec /dev/shm/mxl. L'ingest MXL lit le domaine du nœud de l'ingest (ce nœud, ou le
  # premier worker) ; l'api, où qu'elle soit, lit le catalogue publié par l'ingest (deploy/swarm/stack.mxl.yml).
  local mxl_mem mxl_dom mxl_skip="" mxl_min=${MXL_MIN_FREE_GB:-10}
  [[ "$mxl_min" =~ ^[0-9]+$ ]] || die "MXL_MIN_FREE_GB : nombre de Go attendu."
  mxl_mem=$(grep -h '^MAM_INSTALL_MXL=' "$env_file" 2>/dev/null | tail -n1 | cut -d= -f2- || true)
  [ -n "$mxl_mem" ] || mxl_mem=$(env_get MAM_INSTALL_MXL)
  mxl_dom=${MXL_OPT:-${mxl_mem:-${MAM_INSTALL_MXL_DEFAULT:-/dev/shm/mxl}}}
  if [ "$mxl_dom" != off ] && [ "${FREE_GB:-0}" -lt "$mxl_min" ] && ! docker image inspect mam-ingest-mxl:latest >/dev/null 2>&1 \
     && [ -z "$(docker images -q mam-media-mxl 2>/dev/null)" ]; then
    mxl_skip="${FREE_GB:-?} Go libres sous $DOCKER_ROOT, $mxl_min Go nécessaires pour construire l'image MXL"; mxl_dom=off
  fi
  [ "$mxl_dom" = off ] || [[ "$mxl_dom" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MAM_INSTALL_MXL invalide : chemin absolu attendu."
  # Réglages du cluster : réplicas, capacité, port (lus par scripts/swarm.sh après local.env).
  # Relance : ce qui n'est pas redonné (option ou réponse) reprend la valeur précédente de ce fichier, validée ; il est
  # sourcé par swarm.sh, donc une valeur inattendue est ignorée (défaut), jamais recopiée.
  declare -A PREV=(); local k v
  while IFS='=' read -r k v; do PREV[$k]=$v; done < <(grep -E '^[A-Z][A-Z0-9_]*=' "$env_file" 2>/dev/null || true)
  prev() { [[ "${PREV[$1]:-}" =~ $2 ]] && printf '%s' "${PREV[$1]}"; return 0; }   # prev CLÉ MOTIF
  REPLICAS_OPT=${REPLICAS_OPT:-$(prev API_REPLICAS '^[1-8]$')}
  WORKER_REPLICAS_OPT=${WORKER_REPLICAS_OPT:-$(prev INDEXER_REPLICAS '^[1-4]$')}
  FFMPEG_MAX=${FFMPEG_MAX:-$(prev FFMPEG_MAX_CONTAINERS '^([1-9]|1[0-2])$')}
  local workers=${API_WORKERS_OPT:-$(prev API_WORKERS '^([1-9]|1[0-6])$')} amem
  workers=${workers:-2}
  if [ -n "$API_MEMORY_OPT" ]; then amem=$API_MEMORY_OPT
  elif [ -z "$API_WORKERS_OPT" ] && [ -n "$(prev API_MEMORY '^[0-9]{1,6}[mg]$')" ]; then amem=${PREV[API_MEMORY]}
  else amem=$(( workers * 512 > 1024 ? workers * 512 : 1024 ))m; fi
  {
    echo "# Écrit par scripts/install.sh --swarm ($(date -u +%F)) ; relancer le script pour modifier."
    # Option ou réponse > valeur précédente > défaut.
    v=${MAM_ENV_OPT:-$(prev MAM_ENV '^[a-z][a-z0-9-]{0,30}$')}; echo "MAM_ENV=${v:-production}"
    v=${API_PORT:-$(prev MAM_HTTP_PORT '^[0-9]{1,5}$')}; echo "MAM_HTTP_PORT=${v:-8000}"
    # Adresse de rappel des workflows en HTTP direct (production : https://MAM_HOST, stack.prod.yml) : valeur
    # précédente, sinon http://IP du manager:port.
    local pu; pu=$(prev MAM_PUBLIC_URL '^https?://[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$')
    if [ -z "$pu" ]; then
      pu=$(docker info --format '{{.Swarm.NodeAddr}}' 2>/dev/null || true)
      is_ip "$pu" || pu=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
      pu=http://${pu:-localhost}:${v:-8000}
    fi
    echo "MAM_PUBLIC_URL=$pu"
    v=${STORAGE_ROOT:-$(prev MAM_STORAGE_ROOT '^/[A-Za-z0-9._/-]+$')}; echo "MAM_STORAGE_ROOT=${v:-/srv/mam/storages}"
    [ -z "$MINIO_DIR" ] || echo "MINIO_DATA_DIR=$MINIO_DIR"   # médias MinIO sur le nœud data (vide : volume Docker)
    echo "DOCKER_GID=$SOCK_GID"
    [ -z "$wlist" ] || echo "MAM_WORKERS=\"$wlist\""
    [ -z "$gf_user" ] || echo "GRAFANA_ADMIN_USER=$gf_user"
    echo "API_REPLICAS=${REPLICAS_OPT:-2}"
    echo "INDEXER_REPLICAS=${WORKER_REPLICAS_OPT:-1}"
    echo "TRANSCODER_REPLICAS=${WORKER_REPLICAS_OPT:-1}"
    echo "API_WORKERS=$workers"
    echo "API_MEMORY=${amem,,}"
    echo "FFMPEG_MAX_CONTAINERS=${FFMPEG_MAX:-4}"
    # Places GPU (NVENC) de chaque nœud FFmpeg, en plus des places CPU : option ou réponse > valeur précédente > auto.
    v=${FFMPEG_GPU_MAX:-$(prev FFMPEG_MAX_GPU_CONTAINERS '^[0-8]$')}
    echo "FFMPEG_MAX_GPU_CONTAINERS=$(gpu_places "${v:-auto}")"
    # CPU par conteneur FFmpeg : calculés sur le nœud media (le plus petit worker s'il y en a ; sinon --ffmpeg-cpus N).
    local fmode; fmode=$(choice "${FFMPEG_CPUS_OPT:-$(prev MAM_INSTALL_FFMPEG_CPUS '^(auto|[0-9]{1,2}(\.[05])?)$')}" MAM_INSTALL_FFMPEG_CPUS auto)
    echo "MAM_INSTALL_FFMPEG_CPUS=$fmode"
    # Plusieurs workers : chacun porte sa part des places du cluster (arrondie au-dessus).
    local nw=${#WORKERS[@]}; [ "$nw" -ge 1 ] || nw=1
    if [ "$fmode" = auto ]; then echo "FFMPEG_CONTAINER_CPUS=$(CPUS=${wcpus:-$CPUS} ffmpeg_cpus_auto $(( (${FFMPEG_MAX:-4} + nw - 1) / nw )))"
    else echo "FFMPEG_CONTAINER_CPUS=$fmode"; fi
    [ "$GPU_MODE" = off ] && { echo "FFMPEG_NVENC=off"; echo "FFMPEG_OPENCL=off"; echo "FFMPEG_WHISPER_GPU=off"; }
    if [ -n "$ES_HEAP_OPT" ]; then local h; h=$(size_mb "$ES_HEAP_OPT")
      echo "ES_JAVA_OPTS=\"-Xms${h}m -Xmx${h}m\""; echo "ES_MEMORY=$((h * 2 > h + 1536 ? h * 2 : h + 1536))m"
    elif [ -n "$(prev ES_JAVA_OPTS '^"-Xms[0-9]+m -Xmx[0-9]+m"$')" ] && [ -n "$(prev ES_MEMORY '^[0-9]+[mMgG]$')" ]; then
      echo "ES_JAVA_OPTS=${PREV[ES_JAVA_OPTS]}"; echo "ES_MEMORY=${PREV[ES_MEMORY]}"; fi
    if [ -n "$PG_MEMORY_OPT" ]; then local pm; pm=$(size_mb "$PG_MEMORY_OPT")
      echo "POSTGRES_MEMORY=${pm}m"; echo "POSTGRES_SHARED_BUFFERS=$((pm / 4))MB"; echo "POSTGRES_EFFECTIVE_CACHE_SIZE=$((pm * 3 / 4))MB"
    else for k in POSTGRES_MEMORY POSTGRES_SHARED_BUFFERS POSTGRES_EFFECTIVE_CACHE_SIZE; do
        v=$(prev "$k" '^[0-9]+(m|MB)$'); [ -z "$v" ] || echo "$k=$v"; done; fi
    if [ -n "$MINIO_MEMORY_OPT" ]; then echo "MINIO_MEMORY=${MINIO_MEMORY_OPT,,}"
    else v=$(prev MINIO_MEMORY '^[0-9]{1,6}[mg]$'); [ -z "$v" ] || echo "MINIO_MEMORY=$v"; fi
    # Ressources par service : option ou réponse, sinon valeur précédente ; prioritaires sur local.env.
    local s
    for s in "${RESOURCES[@]}"; do
      k=${s%%|*}; v=${RES_OPT[$k]:-${PREV[$k]:-}}
      if [ -n "$v" ] && res_ok "$k" "$v"; then echo "$k=$v"; fi
    done
    # Choix MXL mémorisé (--no-mxl : off ; --mxl-domain : chemin ; vide : défaut) ; domaine actif lu par swarm.sh.
    echo "MAM_INSTALL_MXL=${MXL_OPT:-$mxl_mem}"
    echo "MAM_INSTALL_DEPLOY=$deploy_env"
    echo "MAM_INSTALL_LOGS=$WITH_LOGS"; echo "MAM_INSTALL_MONITORING=$WITH_MON"   # composants : choix mémorisés
    echo "MAM_INSTALL_SWAGGER=$WITH_SWAGGER"; echo "MAM_INSTALL_GPU=$GPU_MODE"   # local (HTTP direct) ou prod (HTTPS par Traefik) : choix mémorisé
    [ "$mxl_dom" = off ] || echo "MXL_DOMAIN=$mxl_dom"
  } > "$env_file"
  ok "réglages du cluster : $env_file (API ${REPLICAS_OPT:-2} réplica(s) × $workers processus, workers ${WORKER_REPLICAS_OPT:-1}, FFmpeg ≤ ${FFMPEG_MAX:-4})"
  # Connexions PostgreSQL au pire (chaque processus à DB_POOL_SIZE + DB_MAX_OVERFLOW) face à max_connections.
  local pp maxc procs
  mamenv_num() { grep -h "^$1=" deploy/swarm/mam.env 2>/dev/null | tail -n1 | cut -d= -f2- | grep -E '^[0-9]+$' || echo "$2"; }
  pp=$(( $(mamenv_num DB_POOL_SIZE 5) + $(mamenv_num DB_MAX_OVERFLOW 10) )); maxc=$(mamenv_num POSTGRES_MAX_CONNECTIONS 200)
  procs=$(( ${REPLICAS_OPT:-2} * workers + 2 * ${WORKER_REPLICAS_OPT:-1} + ${#WORKERS[@]} + 4 ))
  if [ $(( procs * pp )) -gt "$maxc" ]; then
    warn "PostgreSQL : jusqu'à $(( procs * pp )) connexions en pointe ($procs processus × $pp) pour max_connections=$maxc. Augmenter POSTGRES_MAX_CONNECTIONS ou réduire DB_MAX_OVERFLOW dans deploy/swarm/mam.env (docs/configuration.md)."
  fi
  if [ -n "$mxl_skip" ]; then warn "MXL non activé : $mxl_skip."
  elif [ "$mxl_dom" = off ]; then ok "MXL non (--no-mxl)"
  else ok "MXL oui (domaine $mxl_dom sur le nœud de l'ingest$([ -n "$wlist" ] && echo " : ${wlist%% *}, où doivent tourner les applications MXL") ; première construction de l'image : 20 à 40 min)"
    info "MXL : fichiers du domaine lisibles par l'utilisateur 10001 (droits, groupe ou umask de l'application qui écrit les flux) ; encodage à la réception : INGEST_CPUS 4 par défaut."
  fi
  if [ "$GPU_MODE" != off ] && [ -n "$wlist" ]; then
    step "GPU des workers (NVENC et décodage NVDEC, contrôle PAD OpenCL, transcription Whisper)"
    for w in $wlist; do worker_gpu "$w"; done
  fi
  if [ "$BUILD" = 1 ]; then step "Images (scripts/swarm.sh build)"; "$sw" build || die "construction des images en échec"; fi
  step "Secrets Swarm"
  # Fichiers de nœud de storage-mounter (database_url, mounter_token, jeton des montages) : sans droit d'écriture sur
  # leur dossier, les secrets Swarm étaient créés sans eux et le montage SMB/NFS ne démarrait jamais. Le dossier est
  # donné une fois (sudo) à l'utilisateur qui lance l'installation (membre du groupe docker, donc déjà équivalent root).
  local nsd=${MAM_NODE_SECRETS:-/etc/mam/secrets}
  if ! { mkdir -p "$nsd" 2>/dev/null && [ -w "$nsd" ] && [ -x "$nsd" ]; }; then
    [ "$(id -u)" != 0 ] && command -v sudo >/dev/null || die "$nsd non inscriptible (droits : sudo -E scripts/install.sh --swarm)"
    info "dossier des secrets de nœud $nsd : création avec sudo (propriétaire $(id -un), 0700)"
    sudo install -d -m 700 -o "$(id -un)" -g "$(id -gn)" "$nsd" && sudo chown "$(id -un):$(id -gn)" "$nsd" && sudo chmod 700 "$nsd" \
      && { [ "$(dirname "$nsd")" != /etc/mam ] || sudo chmod 755 /etc/mam; } \
      || die "$nsd non créé : sudo install -d -m 700 -o $(id -un) $nsd (ou sudo -E scripts/install.sh --swarm)"
    ok "dossier des secrets de nœud prêt : $nsd"
  fi
  # Installation Compose antérieure : mêmes secrets que ses données (volumes mam_* repris tels quels).
  if [ -f "$ENV_FILE" ]; then "$sw" secrets --from-env "$ENV_FILE"; else "$sw" secrets; fi \
    || die "création des secrets en échec (droits : sudo -E scripts/install.sh --swarm)"
  if [ "$deploy_env" = prod ] && [ -n "$TLS_CERT_OPT" ]; then
    step "Certificat HTTPS fourni"
    "$sw" tls "$TLS_CERT_OPT" "$TLS_KEY_OPT" || die "certificat refusé (voir ci-dessus)"
  fi
  if [ "$tf_change" = 1 ]; then
    "$sw" dashboard-password --user "$tf_user" --keep || die "identifiants du tableau de bord Traefik non enregistrés (voir ci-dessus)"
  fi
  if [ "$START" = 0 ]; then printf '\nConfiguration Swarm prête (--no-start) : scripts/swarm.sh deploy %s\n' "$deploy_env"; exit 0; fi
  local args=(); [ "$WITH_LOGS" = 0 ] && args+=(--no-logs); [ "$WITH_MON" = 0 ] && args+=(--no-monitoring)
  step "Déploiement de la pile « mam » ($([ "$deploy_env" = prod ] && echo "production, HTTPS par Traefik" || echo "HTTP direct"))"
  "$sw" deploy "$deploy_env" "${args[@]}" || die "déploiement en échec (cause et remède ci-dessus ; état : scripts/swarm.sh status)"
  [ "$GF_SWARM_APPLY" = 0 ] || gf_swarm_apply "$gf_user"
  # Services de montage SMB/NFS (principal et workers) : démarrés par « swarm.sh deploy » (ensure_mounters), contrôlés
  # par « swarm.sh verify » ci-dessous.
  local w
  if [ "$WITH_MON" = 1 ] || [ "$WITH_LOGS" = 1 ]; then "$sw" setup || warn "comptes de supervision non créés : scripts/swarm.sh setup"; fi
  step "Vérification"
  "$sw" verify "$app_url" "${verify_urls[@]}" || warn "vérification incomplète : scripts/swarm.sh status"
  # GPU : essai réel par le lanceur FFmpeg de chaque worker (comme en Compose : conteneur de job + h264_nvenc / OpenCL).
  if [ "$GPU_MODE" != off ] && [ -n "$wlist" ]; then
    local r gw
    for w in $wlist; do
      gw=0; [[ " ${WORKER_GPU_READY[*]} " == *" $w "* ]] && gw=1
      r=$(swarm_gpu_check "$w" nvenc)
      case "$r" in
        OUI*) ok "$w : transcodage GPU vérifié (encodage d'essai h264_nvenc dans un conteneur de job ; décodage NVDEC des sources 4:2:0)" ;;
        *) if [ $gw = 1 ]; then warn "$w : GPU configuré mais NVENC inutilisable dans les conteneurs de job : ${r#NON } — transcodage CPU."
           else ok "$w : transcodage CPU : ${r#NON }"; fi ;;
      esac
      r=$(swarm_gpu_check "$w" opencl)
      case "$r" in
        OUI*) ok "$w : contrôle PAD sur GPU vérifié (analyse EBU R 103 d'essai OpenCL)" ;;
        *) if [ $gw = 1 ]; then warn "$w : GPU configuré mais OpenCL inutilisable dans les conteneurs de job : ${r#NON } — contrôle PAD sur CPU."
           else ok "$w : contrôle PAD (EBU R 103) sur CPU : ${r#NON }"; fi ;;
      esac
      r=$(swarm_gpu_check "$w" cuda)
      case "$r" in
        OUI*) ok "$w : transcription Whisper sur GPU vérifiée (transcription d'essai CUDA dans un conteneur de job)" ;;
        *) warn "$w : transcription Whisper indisponible, GPU NVIDIA obligatoire : ${r#NON }" ;;
      esac
    done
  fi
  local setup_st ip code pub_url
  ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
  if [ "$deploy_env" = prod ]; then
    pub_url=https://$mam_host
    printf '\nTheia en mode Swarm (production) : %s (HTTPS par Traefik sur ce manager ; HTTP redirigé), %s réplica(s) de l'\''API.\n' "$pub_url" "${REPLICAS_OPT:-2}"
    [ -z "$host_ips" ] || printf '  Aussi par adresse IP : https://%s (Grafana : https://%s:3000 ; Traefik : https://%s:8443).\n' "${host_ips%%,*}" "${host_ips%%,*}" "${host_ips%%,*}"
    printf '  Tableau de bord Traefik : https://traefik.%s (Paramètres → Outils), utilisateur « %s » ; mot de passe : cat %s/%s (changer : --reset-traefik-credentials)\n' "$mam_host" "${tf_user:-admin}" "$PWD" "$TF_SECRET"
    if [ -s secrets/tls/ca.pem ] && docker secret ls --filter label=mam.tls=self-signed -q 2>/dev/null | grep -q .; then
      printf '  Certificat auto-signé : importer %s/secrets/tls/ca.pem comme autorité de confiance sur les postes (navigateurs).\n' "$PWD"
    fi
    printf '  Pare-feu : ouvrir 80/tcp et 443/tcp%s de ce serveur aux utilisateurs (scripts/firewall.sh --https).\n' "${host_ips:+, 3000/tcp et 8443/tcp}"
  else
    pub_url=http://${ip:-<IP du manager>}:${API_PORT:-8000}
    printf '\nTheia en mode Swarm : http://<IP du manager>:%s (port publié sur le(s) nœud(s) mam.app, %s réplica(s) de l'\''API au plus).\n' "${API_PORT:-8000}" "${REPLICAS_OPT:-2}"
  fi
  # Premier démarrage : page /setup et code d'installation (même affichage qu'en Compose, conteneur api de ce nœud).
  setup_st=$(curl -fsS -m 10 "${APP_CURL[@]}" "$app_url/setup/status" 2>/dev/null || echo '{}')
  if [[ "$setup_st" == *'"needs_setup":true'* ]]; then
    printf '  → Premier démarrage : ouvrir %s/#/setup pour créer le compte administrateur.\n' "$pub_url"
    printf "    (page disponible uniquement tant qu'aucun administrateur n'existe ; aucun mot de passe par défaut)\n"
    code=$("$sw" setup-code 2>/dev/null || true)
    if [ -n "$code" ]; then printf "    Code d'installation à saisir sur cette page : %s\n" "$code"
    else printf "    Code d'installation : scripts/swarm.sh setup-code (sur un nœud qui exécute mam_api)\n"; fi
  fi
  if [ "$WITH_MON" = 1 ]; then
    local gf_url='http://<IP du manager>:3000'; [ "$deploy_env" != prod ] || gf_url=https://$gf_host
    if [ -s "$GF_SECRET" ]; then printf 'Grafana : %s, administrateur « %s » ; mot de passe : sudo cat %s/%s\n' "$gf_url" "${gf_user:-admin}" "$PWD" "$GF_SECRET"
    else printf 'Grafana : %s, administrateur « %s » ; mot de passe inconnu : relancer avec --reset-grafana-credentials\n' "$gf_url" "${gf_user:-admin}"; fi
  fi
  [ -z "$wlist" ] || printf 'API et données sur %s ; FFmpeg sur %s ; ingest SRT sur %s (ports SRT sur son IP). Limite FFmpeg du cluster : %s.\n' "$self" "$wlist" "${wlist%% *}" "${FFMPEG_MAX:-4}"
  printf 'Réplicas : docker service scale mam_api=N (ou relancer avec --replicas N). Retour à Compose : scripts/swarm.sh rm, puis scripts/install.sh --compose.\n'
  if [ "${#MANUAL[@]}" -gt 0 ]; then printf '\nÀ faire :\n'; for m in "${MANUAL[@]}"; do printf '  - %s\n' "$m"; done; fi
  [ "${#WARNINGS[@]}" = 0 ] || printf '%d avertissement(s) ci-dessus.\n' "${#WARNINGS[@]}"
  exit 0
}
[ "$MODE" = swarm ] && swarm_install

# =========================================================================================================
step "Configuration (.env, secrets)"
# Nom de projet fixe : les volumes mam_ingestwork / mam-ffmpeg-work et l'image mam-transcoder en dépendent.
VOLS_EXIST=0; docker volume inspect mam_pgdata >/dev/null 2>&1 && VOLS_EXIST=1
if [ ! -f "$ENV_FILE" ]; then
  [ "$VOLS_EXIST" -eq 0 ] || die "le volume mam_pgdata existe mais .env est absent : les mots de passe de la base sont inconnus.
       Restaurer le .env d'origine (sauvegarde), ou — après sauvegarde, perte de données — supprimer les volumes mam_*."
  umask 077
  cp .env.example "$ENV_FILE"; chmod 600 "$ENV_FILE"
  # Chaque valeur « change-me… » reçoit un secret aléatoire distinct ; jamais affiché ni passé en argument.
  n=0
  for k in $(grep -E '^[A-Z0-9_]+=change-me' "$ENV_FILE" | cut -d= -f1); do
    v=$(rand_secret)
    env_set "$k" "$v"; n=$((n + 1))
  done
  env_set DATABASE_URL "postgresql+psycopg://$(env_get POSTGRES_USER):$(env_get POSTGRES_PASSWORD)@postgres:5432/$(env_get POSTGRES_DB)"
  ok ".env créé depuis .env.example (droits 600), $n secrets aléatoires générés"
  NEW_ENV=1
else
  chmod 600 "$ENV_FILE"
  added=0
  while IFS= read -r line; do  # variables apparues dans .env.example depuis l'installation
    k=${line%%=*}; grep -q "^$k=" "$ENV_FILE" && continue
    v=${line#*=}; [[ "$v" == change-me* ]] && v=$(rand_secret)
    printf '%s=%s\n' "$k" "$v" >>"$ENV_FILE"; added=$((added + 1))
  done < <(grep -E '^[A-Z0-9_]+=' .env.example)
  ok ".env existant conservé ($added variable(s) nouvelle(s) ajoutée(s))"
  NEW_ENV=0
  PH=$(grep -cE '^[A-Z0-9_]+=change-me' "$ENV_FILE" || true)
  [ "$PH" -eq 0 ] || warn "$PH valeur(s) « change-me » dans .env : secrets de démonstration. Les changer demande une rotation (docs/installation.md, « Secrets »)."
fi

detect_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1; }
HOST_IP=$(detect_ip); HOST_IP=${HOST_IP:-127.0.0.1}

# Réglages : option fournie > valeur déjà en place (même vide) > défaut d'installation.
set_opt() { local k=$1 opt=$2 def=$3
  if [ -n "$opt" ]; then env_set "$k" "$opt"
  elif [ "$NEW_ENV" = 1 ] || ! env_has "$k"; then env_set "$k" "$def"; fi; }
set_opt COMPOSE_PROJECT_NAME "" mam
[ "$(env_get COMPOSE_PROJECT_NAME)" = mam ] || die "COMPOSE_PROJECT_NAME doit valoir « mam » (noms de volumes et d'image fixes)."
set_opt MAM_API_BIND "$API_BIND" 0.0.0.0
set_opt MAM_API_PORT "$API_PORT" 8000
# Adresse de rappel des workflows (briques « Attendre un événement ») : http://IP de ce serveur:port, sauf valeur
# déjà choisie (--set MAM_PUBLIC_URL=… : nom DNS, reverse proxy…).
if [ -z "$(env_get MAM_PUBLIC_URL)" ]; then env_set MAM_PUBLIC_URL "http://$HOST_IP:$(env_get MAM_API_PORT)"; fi
# Grafana : authentifié (compte admin de .env, inscription et accès anonyme désactivés) → réseau local par
# défaut. Prometheus, Alertmanager, Jaeger, exporters (sans authentification) et console MinIO restent locaux.
set_opt CONSOLES_BIND "$CONSOLES_BIND_OPT" 0.0.0.0
is_ip "$(env_get CONSOLES_BIND)" || die "CONSOLES_BIND invalide dans .env : adresse IPv4 attendue."
set_opt STORAGE_HOST_ROOT "$STORAGE_ROOT" /srv/mam/storages
env_set MINIO_DATA_DIR "$MINIO_DIR"   # vide : volume Docker (étape « Stockage des médias »)
set_opt MAM_ENV "$MAM_ENV_OPT" production
set_opt FFMPEG_MAX_CONTAINERS "$FFMPEG_MAX" 4
# Places GPU (NVENC) en plus des places CPU : option ou réponse > valeur en place > auto (4 avec un GPU, 0 sinon).
if [ -n "$FFMPEG_GPU_MAX" ] || [ -z "$(env_get FFMPEG_MAX_GPU_CONTAINERS)" ]; then
  env_set FFMPEG_MAX_GPU_CONTAINERS "$(gpu_places "${FFMPEG_GPU_MAX:-auto}")"
fi
# CPU par conteneur FFmpeg : option > choix mémorisé > auto. Auto : CPU du serveur ÷ places, par pas de 0,5, entre 1
# et 8 — toutes les places restent utilisables (places effectives = min(places, CPU ÷ cette valeur)), et chaque
# transcodage ou contrôle PAD va plus vite quand le serveur a plus de CPU que de places.
FFMPEG_CPUS_MODE=$(choice "$FFMPEG_CPUS_OPT" MAM_INSTALL_FFMPEG_CPUS auto)
valid_cpus "$FFMPEG_CPUS_MODE" || die "MAM_INSTALL_FFMPEG_CPUS invalide dans .env : auto ou 0.5 à 16 attendu."
if [ "$FFMPEG_CPUS_MODE" = auto ]; then FFMPEG_CPUS=$(ffmpeg_cpus_auto "$(env_get FFMPEG_MAX_CONTAINERS)"); else FFMPEG_CPUS=$FFMPEG_CPUS_MODE; fi
env_set FFMPEG_CONTAINER_CPUS "$FFMPEG_CPUS"; env_set MAM_INSTALL_FFMPEG_CPUS "$FFMPEG_CPUS_MODE"
FF_PLACES=$(awk -v c="$CPUS" -v x="$FFMPEG_CPUS" -v n="$(env_get FFMPEG_MAX_CONTAINERS)" 'BEGIN{p=int(c/x); if(p<1)p=1; if(p>n)p=n; print p}')
ok "FFmpeg : $FFMPEG_CPUS CPU par conteneur ($FFMPEG_CPUS_MODE), $FF_PLACES place(s) utilisable(s) selon les CPU sur $(env_get FFMPEG_MAX_CONTAINERS) configurée(s), $CPUS CPU sur ce serveur"
[ "$FF_PLACES" -ge "$(env_get FFMPEG_MAX_CONTAINERS)" ] || warn "--ffmpeg-cpus $FFMPEG_CPUS : seulement $FF_PLACES conteneur(s) FFmpeg simultané(s) sur $CPUS CPU (--ffmpeg-cpus auto pour garder toutes les places)."
# Capacité : processus de l'API et mémoire des services (profil --profile ou options ; sinon valeurs déjà en place).
set_opt API_WORKERS "$API_WORKERS_OPT" 2
if [ -n "$API_MEMORY_OPT" ]; then env_set API_MEMORY "${API_MEMORY_OPT,,}"
elif [ -n "$API_WORKERS_OPT" ]; then mb=$(( API_WORKERS_OPT * 512 > 1024 ? API_WORKERS_OPT * 512 : 1024 )); env_set API_MEMORY "${mb}m"
else set_opt API_MEMORY "" 1g; fi
if [ -n "$ES_HEAP_OPT" ]; then
  h=$(size_mb "$ES_HEAP_OPT")
  env_set ES_JAVA_OPTS "-Xms${h}m -Xmx${h}m"
  env_set ES_MEMORY "$((h * 2 > h + 1536 ? h * 2 : h + 1536))m"          # tas + hors tas (~0,6 Gio mesurés avec un tas de 512m) + marge
fi
if [ -n "$PG_MEMORY_OPT" ]; then
  pm=$(size_mb "$PG_MEMORY_OPT")
  env_set POSTGRES_MEMORY "${pm}m"
  env_set POSTGRES_SHARED_BUFFERS "$((pm / 4))MB"
  env_set POSTGRES_EFFECTIVE_CACHE_SIZE "$((pm * 3 / 4))MB"
else
  set_opt POSTGRES_MEMORY "" 512m
fi
if [ -n "$MINIO_MEMORY_OPT" ]; then env_set MINIO_MEMORY "${MINIO_MEMORY_OPT,,}"; else set_opt MINIO_MEMORY "" 768m; fi
set_opt REDIS_MEMORY "" 384m
# Ressources par service (options --*-cpus / --*-memory ou réponses) ; sinon valeurs déjà en place.
for _s in "${RESOURCES[@]}"; do
  _k=${_s%%|*}; [ -z "${RES_OPT[$_k]+x}" ] || { env_set "$_k" "${RES_OPT[$_k]}"; ok "ressource $_k=${RES_OPT[$_k]} (.env)"; }
done
# Somme des limites (services principaux + conteneurs FFmpeg) comparée à la mémoire de la machine.
mem_of() { size_mb "$(env_get "$1")" 2>/dev/null || echo "$2"; }
es_mb=$(env_get ES_MEMORY); es_mb=$(size_mb "${es_mb:-2048m}" 2>/dev/null || echo 2048)
ff_mb=$(size_mb "$(env_get FFMPEG_CONTAINER_MEMORY | tr -d ' ')" 2>/dev/null || echo 768)
TOTAL_MB=$(( $(mem_of API_MEMORY 1024) + $(mem_of POSTGRES_MEMORY 512) + $(mem_of MINIO_MEMORY 768) + $(mem_of REDIS_MEMORY 384) \
  + es_mb + ($(env_get FFMPEG_MAX_CONTAINERS) + $(env_get FFMPEG_MAX_GPU_CONTAINERS || true) + 0) * ff_mb + 2000 ))            # + services secondaires, supervision, système
if [ "$TOTAL_MB" -gt $(( MEM_MB * 9 / 10 )) ]; then
  warn "limites mémoire cumulées ≈ $TOTAL_MB Mo pour $MEM_MB Mo sur cette machine : réduisez --es-heap, --pg-memory, --minio-memory ou --ffmpeg-max."
else
  ok "capacité : API $(env_get API_WORKERS) processus, FFmpeg ≤ $(env_get FFMPEG_MAX_CONTAINERS) + $(env_get FFMPEG_MAX_GPU_CONTAINERS) sur GPU, limites mémoire cumulées ≈ $TOTAL_MB Mo / $MEM_MB Mo"
fi
set_opt INGEST_BIND "$INGEST_BIND_OPT" 127.0.0.1
[ -z "$INGEST_PORTS" ] || { env_set INGEST_PORT_MIN "$IP_MIN"; env_set INGEST_PORT_MAX "$IP_MAX"; }
# Adresse annoncée aux émetteurs SRT : jamais figée sur l'IP détectée (elle deviendrait fausse si l'IP change
# ou si ce .env est copié sur une autre machine). Vide = détection à chaque requête par l'API.
set_opt INGEST_PUBLIC_HOST "$PUBLIC_HOST" ""
[ "$PUBLIC_HOST_CLEAR" = 0 ] || env_set INGEST_PUBLIC_HOST ""   # réponse « auto » : détection à chaque requête
CUR_PUB=$(env_get INGEST_PUBLIC_HOST)
if [[ "$CUR_PUB" =~ ^[0-9]+(\.[0-9]+){3}$ ]] && ! ip -4 -o addr show 2>/dev/null | grep -qw "inet $CUR_PUB"; then
  warn "INGEST_PUBLIC_HOST=$CUR_PUB n'est pas une adresse de cette machine : l'adresse SRT affichée sera fausse." \
       "Videz-la (détection automatique) ou relancez avec --public-host <IP de ce serveur>."
fi
env_set DOCKER_GID "$SOCK_GID"
# Composants (choix mémorisés pour les exécutions suivantes).
env_set MAM_INSTALL_LOGS "$WITH_LOGS"; env_set MAM_INSTALL_MONITORING "$WITH_MON"
env_set MAM_INSTALL_SWAGGER "$WITH_SWAGGER"; env_set MAM_INSTALL_GPU "$GPU_MODE"
# Swagger UI /docs et /openapi.json : documentation seule, chaque appel reste authentifié.
[ "$WITH_SWAGGER" = 1 ] && env_set API_DOCS_ENABLED true || env_set API_DOCS_ENABLED false
# --no-gpu : jamais de NVENC, d'analyse OpenCL ni de Whisper sur GPU ; sinon détection réelle par job (auto, défaut).
for k in FFMPEG_NVENC FFMPEG_OPENCL FFMPEG_WHISPER_GPU; do
  if [ "$GPU_MODE" = off ]; then env_set "$k" off
  elif [ -n "$OPT_GPU" ] || ! env_has "$k"; then env_set "$k" auto; fi
done
FILES=docker-compose.yml
[ "$WITH_LOGS" = 1 ] && FILES+=:docker-compose.logs.yml
[ "$WITH_MON" = 1 ] && FILES+=:docker-compose.monitoring.yml
# Ingest MXL : option > choix mémorisé (MAM_INSTALL_MXL : chemin du domaine, ou « off ») > défaut : activé avec
# /dev/shm/mxl. Garde d'espace : la première construction de l'image MXL (SDK, Rust, vcpkg) demande ~6 Go de cache ;
# sous MXL_MIN_FREE_GB Go libres (10 par défaut) et sans image déjà construite, MXL n'est pas activé pour cette
# exécution (choix non mémorisé : il le sera à une exécution ultérieure, une fois l'espace libéré).
MXL_DEFAULT_DOMAIN=${MAM_INSTALL_MXL_DEFAULT:-/dev/shm/mxl}   # variable : tests seulement
MXL_MEM=$(env_get MAM_INSTALL_MXL)
if [ -n "$MXL_OPT" ]; then MXL_DOMAIN_CHOICE=$MXL_OPT
elif [ -n "$MXL_MEM" ]; then MXL_DOMAIN_CHOICE=$MXL_MEM
else MXL_DOMAIN_CHOICE=$MXL_DEFAULT_DOMAIN; fi
MXL_SKIPPED=""
MXL_MIN_FREE_GB=${MXL_MIN_FREE_GB:-10}
[[ "$MXL_MIN_FREE_GB" =~ ^[0-9]+$ ]] || die "MXL_MIN_FREE_GB : nombre de Go attendu."
# Mémorisé : « off » (--no-mxl) ou le chemin donné par --mxl-domain ; vide = défaut (activé, /dev/shm/mxl).
if [ -n "$MXL_OPT" ]; then env_set MAM_INSTALL_MXL "$MXL_OPT"; else env_set MAM_INSTALL_MXL "$MXL_MEM"; fi
if [ "$MXL_DOMAIN_CHOICE" != off ] && [ "${FREE_GB:-0}" -lt "$MXL_MIN_FREE_GB" ] \
   && ! docker image inspect mam-ingest-mxl:latest >/dev/null 2>&1; then
  MXL_SKIPPED="${FREE_GB:-?} Go libres sous $DOCKER_ROOT, $MXL_MIN_FREE_GB Go nécessaires pour construire l'image MXL"
  MXL_DOMAIN_CHOICE=off
fi
[ "$MXL_DOMAIN_CHOICE" = off ] && MXL_DOMAIN_CHOICE=
if [ -n "$MXL_DOMAIN_CHOICE" ]; then
  [[ "$MXL_DOMAIN_CHOICE" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MAM_INSTALL_MXL invalide dans .env : chemin absolu attendu."
  FILES+=:docker-compose.mxl.yml
  env_set MXL_DOMAIN "$MXL_DOMAIN_CHOICE"
  # Le dossier n'est PAS créé ici : sous /dev/shm, un dossier appartenant à un utilisateur ordinaire (uid ≥ 1000)
  # est effacé par systemd-logind à la fin de sa dernière session (RemoveIPC=yes par défaut), constaté en
  # production. Docker le crée au démarrage des conteneurs, au nom de root (jamais nettoyé), et le recrée après un
  # redémarrage du serveur.
  if [ ! -d "$MXL_DOMAIN_CHOICE" ]; then
    ok "domaine MXL $MXL_DOMAIN_CHOICE : créé par Docker au démarrage (propriétaire root)"
  else
    owner=$(stat -c %u "$MXL_DOMAIN_CHOICE" 2>/dev/null || echo 0)
    case "$MXL_DOMAIN_CHOICE" in
      /dev/shm/*) if [ "$owner" -ge 1000 ] 2>/dev/null; then
          warn "domaine MXL $MXL_DOMAIN_CHOICE appartenant à l'utilisateur $owner : systemd l'efface à la fin de sa dernière session (RemoveIPC). Le donner à root : sudo chown root: $MXL_DOMAIN_CHOICE (ou le supprimer : Docker le recréera), puis docker compose up -d --no-deps --force-recreate api ingest."
          MANUAL+=("MXL : $MXL_DOMAIN_CHOICE appartient à l'utilisateur $owner et sera effacé à la fin de sa session : sudo chown root: $MXL_DOMAIN_CHOICE")
        fi ;;
    esac
  fi
  if [ -d "$MXL_DOMAIN_CHOICE" ] && [ "$(stat -f -c %T "$MXL_DOMAIN_CHOICE" 2>/dev/null)" != tmpfs ]; then
    warn "domaine MXL $MXL_DOMAIN_CHOICE hors d'un tmpfs : MXL attend un dossier en mémoire (ex. /dev/shm/mxl)."
  fi
  MANUAL+=("MXL : les fichiers du domaine $MXL_DOMAIN_CHOICE doivent être lisibles par l'utilisateur 10001 (droits, groupe ou umask de l'application qui écrit les flux). Encodage à la réception : prévoir INGEST_CPUS ≥ 4 en Full HD.")
fi
FILES+=:docker-compose.override.yml
env_set COMPOSE_FILE "$FILES"
ok "projet mam ; interface sur $(env_get MAM_API_BIND):$(env_get MAM_API_PORT) ; environnement $(env_get MAM_ENV) ; FFmpeg ≤ $(env_get FFMPEG_MAX_CONTAINERS) conteneurs"
ok "fichiers Compose : $FILES"
apply_settings "$ENV_FILE"
if [ -n "$MXL_SKIPPED" ]; then
  warn "MXL non activé pour cette exécution : $MXL_SKIPPED. Libérer de l'espace puis relancer le script (MXL sera activé), ou --no-mxl pour ne plus le proposer."
  MANUAL+=("MXL : non activé faute d'espace disque ($MXL_SKIPPED).")
else
  ok "MXL $([ -n "$MXL_DOMAIN_CHOICE" ] && echo "oui (domaine $MXL_DOMAIN_CHOICE ; première construction de l'image : 20 à 40 min)" || echo "non (--no-mxl)")"
fi
ok "logs $([ "$WITH_LOGS" = 1 ] && echo oui || echo non) ; supervision $([ "$WITH_MON" = 1 ] && echo oui || echo non) ; Swagger $([ "$WITH_SWAGGER" = 1 ] && echo oui || echo non) ; GPU $GPU_MODE"

# =========================================================================================================
step "Ports publiés (docker-compose.override.yml)"
MARK="# Généré par scripts/install.sh"
if [ -f docker-compose.override.yml ] && ! grep -q "^$MARK" docker-compose.override.yml; then
  ok "override écrit à la main conservé tel quel (vérifier qu'il publie l'api ; les autres ports restent locaux par défaut)"
  [ "$WITH_MON" = 1 ] && info "le service grafana doit exister dans COMPOSE_FILE si l'override le mentionne"
else
  {
    echo "$MARK — régénéré à chaque exécution ; pour le personnaliser, retirer cette première ligne."
    echo "# Interface et API sur le réseau (http://IP:PORT, sans TLS : ne pas rediriger vers Internet)."
    echo "# Grafana (authentifié) sur CONSOLES_BIND ; Loki, Prometheus, Jaeger, exporters, console MinIO et"
    echo "# données : boucle locale uniquement (accès : tunnel SSH ou poste local)."
    echo "services:"
    echo "  api:"
    echo "    ports: !override [\"\${MAM_API_BIND:-0.0.0.0}:\${MAM_API_PORT:-8000}:8000\"]"
    echo "  minio:"
    echo "    ports: !override [\"127.0.0.1:9001:9001\"]"
    [ "$WITH_MON" = 1 ] && { echo "  grafana:"; echo "    ports: !override [\"\${CONSOLES_BIND:-127.0.0.1}:3000:3000\"]"; }
    true
  } >docker-compose.override.yml
  CB=$(env_get CONSOLES_BIND)
  ok "override écrit : api sur $(env_get MAM_API_BIND)$( [ "$WITH_MON" = 1 ] && echo ", Grafana sur $CB") ; console MinIO, Prometheus, Jaeger, Loki non publiés"
fi
docker compose config -q || die "configuration Compose invalide (docker compose config)."
ok "configuration Compose valide"

# =========================================================================================================
# (fonctions Grafana : définies avant swarm_install, qui les utilise aussi)
if [ "$WITH_MON" = 1 ]; then
  step "Administrateur Grafana"
  GF_EXISTS=0; docker volume inspect mam_grafanadata >/dev/null 2>&1 && GF_EXISTS=1
  CUR_USER=$(env_get GRAFANA_ADMIN_USER); CUR_USER=${CUR_USER:-admin}
  # Migration : mot de passe autrefois dans .env → fichier secret (mêmes identifiants, rien ne change dans Grafana).
  OLD_ENV_PASS=$(env_get GRAFANA_ADMIN_PASSWORD)
  if [ -n "$OLD_ENV_PASS" ] && [ ! -s "$GF_SECRET" ]; then
    gf_write_secret "$OLD_ENV_PASS"; ok "mot de passe Grafana déplacé de .env vers $GF_SECRET (identifiants inchangés)"
  fi
  env_has GRAFANA_ADMIN_PASSWORD && env_del GRAFANA_ADMIN_PASSWORD; OLD_ENV_PASS=
  env_has GRAFANA_ADMIN_USER || env_set GRAFANA_ADMIN_USER "$CUR_USER"
  if [ "$GF_EXISTS" = 0 ] || [ ! -s "$GF_SECRET" ]; then
    # Première initialisation de Grafana : le compte saisi (ou aléatoire sans terminal) sera créé au démarrage.
    if [ "$GF_EXISTS" = 1 ]; then
      warn "Grafana est déjà initialisé mais son mot de passe est introuvable ($GF_SECRET) : le compte ci-dessous ne sera pris en compte qu'après « docker compose exec grafana grafana cli admin reset-admin-password --password-from-stdin » (voir docs/installation.md)."
    fi
    if gf_ask "$CUR_USER"; then
      ok "administrateur Grafana : $GF_NEW_USER (mot de passe saisi, non affiché)"
    else
      GF_NEW_USER=${GF_USER_OPT:-$CUR_USER}; GF_NEW_PASS=$(rand_secret)
      ok "administrateur Grafana : $GF_NEW_USER, mot de passe aléatoire (sans terminal ; lisible dans $GF_SECRET)"
    fi
    gf_write_secret "$GF_NEW_PASS"; env_set GRAFANA_ADMIN_USER "$GF_NEW_USER"; GF_NEW_PASS=
  else
    want=0
    if [ "$GF_RESET" = 1 ] || [ -n "$GF_USER_OPT" ] || [ -n "$GF_PASS_FILE" ]; then
      [ "$GF_RESET" = 1 ] || warn "Grafana déjà installé : --grafana-user / --grafana-password-file ignorés sans --reset-grafana-credentials (identifiants inchangés)."
      if [ "$GF_RESET" = 1 ]; then
        info "Grafana est déjà installé (compte « $CUR_USER ») : ses identifiants vont être REMPLACÉS ; les sessions ouvertes devront se reconnecter."
        confirm "remplacer le nom et le mot de passe de l'administrateur Grafana ?" && want=1
      fi
    elif [ -t 0 ] && [ "$YES" = 0 ]; then
      info "Grafana est déjà installé : administrateur « $CUR_USER », identifiants conservés."
      confirm_soft "modifier le nom ou le mot de passe de l'administrateur Grafana ?" && want=1
    else
      ok "Grafana déjà installé : administrateur « $CUR_USER », identifiants conservés"
    fi
    if [ "$want" = 1 ]; then
      [ "$START" = 1 ] || die "changement des identifiants d'un Grafana existant : la pile doit démarrer (retirer --no-start)."
      GF_OLD_USER=$CUR_USER; GF_OLD_PASS=$(cat "$GF_SECRET")
      gf_ask "$CUR_USER" || die "saisie impossible sans terminal : utiliser --grafana-password-file."
      GF_APPLY=1
      ok "nouveaux identifiants Grafana enregistrés ; appliqués à Grafana après son démarrage"
    fi
  fi
  MANUAL+=("Grafana : compte $(env_get GRAFANA_ADMIN_USER) ; mot de passe dans $ROOT/$GF_SECRET (lisible par $(id -un) seulement). Changer : scripts/install.sh --reset-grafana-credentials.")
fi

# =========================================================================================================
step "Dossier des stockages SMB/NFS"
SR=$(env_get STORAGE_HOST_ROOT)
case "$SR" in /*) ;; *) SR="$ROOT/${SR#./}" ;; esac
if [ ! -d "$SR" ]; then
  if mkdir -p "$SR" 2>/dev/null; then ok "créé : $SR"
  elif command -v sudo >/dev/null && confirm "créer $SR avec sudo ?"; then sudo mkdir -p "$SR"; ok "créé (sudo) : $SR"
  else die "impossible de créer $SR (droits) : le créer à la main ou choisir --storage-root."; fi
else ok "existe : $SR"; fi
# rshared exige que le point de montage contenant soit partagé (systemd : oui par défaut).
PROP=$(findmnt -n -o PROPAGATION -T "$SR" 2>/dev/null || echo inconnu)
if [[ "$PROP" == shared* ]]; then ok "propagation des montages : $PROP"
else warn "propagation « $PROP » sur $SR : storage-mounter demande un montage partagé. Corriger : sudo mount --make-rshared \"$(findmnt -n -o TARGET -T "$SR")\" (à rendre permanent, docs/installation.md)."; fi
MANUAL+=("Stockages SMB/NFS : à déclarer dans l'interface (menu Stockage) ; identifiants SMB saisis là, jamais dans un fichier.")

[ "$START" = 1 ] || { printf '\nConfiguration prête (--no-start) : docker compose up -d pour démarrer.\n'; exit 0; }

# =========================================================================================================
if [ "$BUILD" = 1 ]; then
  step "Construction des images (premier passage : 10 à 20 min, compilation de bmx incluse)"
  docker compose build --pull || die "construction échouée (voir la sortie ci-dessus ; espace disque : df -h $DOCKER_ROOT)."
  docker image inspect mam-transcoder:latest >/dev/null 2>&1 || die "image mam-transcoder:latest absente après construction (image des jobs FFmpeg)."
  ok "images construites (mam-api, mam-indexer, mam-transcoder, mam-storage-mounter…)"
  docker builder prune -f >/dev/null 2>&1 && info "cache de construction inutilisé libéré"
fi

# =========================================================================================================
step "Démarrage (migrations de la base appliquées par l'api)"
compose_diagnosis() {  # compose_diagnosis SERVICE : extrait des logs, cause probable et remède (code 1 : inconnue)
  local s=$1 logs d line
  logs=$(docker compose logs --tail 80 --no-log-prefix "$s" 2>&1 || true)
  while IFS= read -r line; do [ -n "$line" ] && printf '        | %s\n' "$line"; done < <(diagnose_excerpt <<<"$logs")
  if d=$(diagnose_cause compose <<<"$logs"); then
    printf '  cause probable : %s\n  remède : %s\n' "$(sed -n 1p <<<"$d")" "$(sed -n 2p <<<"$d")"
    return 0
  fi
  printf '  cause non reconnue : docker compose logs %s\n' "$s"; return 1
}
wait_healthy() {  # wait_healthy SERVICE SECONDES ; 2 : redémarre en boucle pour une cause reconnue (affichée)
  local s=$1 t=$2 i st c reported=0
  for ((i = 0; i < t; i += 3)); do
    c=$(docker compose ps -q "$s" 2>/dev/null | head -n1)
    st=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$c" 2>/dev/null || echo absent)
    [ "$st" = healthy ] && return 0
    # Plantage en boucle (3 redémarrages) : inutile d'attendre la fin du délai si la cause est reconnue.
    if [ $reported = 0 ] && [ "$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null || echo 0)" -ge 3 ]; then
      printf '\n  %s redémarre en boucle :\n' "$s"
      compose_diagnosis "$s" && return 2
      reported=1
    fi
    sleep 3
  done
  [ $reported = 1 ] || { printf '\n  %s pas sain après %s s :\n' "$s" "$t"; compose_diagnosis "$s" || true; }
  return 1
}
# Données d'une version précédente (PostgreSQL 16, Redis 7.4) : à migrer avant de démarrer les nouvelles images, sinon
# PostgreSQL 18 créerait une base vide à côté et Valkey refuserait de démarrer.
scripts/upgrade-datastores.sh --check >&2 || die "données à migrer avant la mise à jour : sauvegarde (scripts/backup.sh), docker compose down, scripts/upgrade-datastores.sh, puis relancer ce script."
if [ "$WITH_MON" = 1 ]; then
  docker compose up -d postgres >/dev/null; wait_healthy postgres 120 || die "PostgreSQL ne devient pas sain (cause et remède ci-dessus)."
  docker compose --profile setup run --rm observability-setup >/dev/null \
    && ok "supervision : comptes de lecture Elasticsearch / PostgreSQL" || die "observability-setup a échoué (docker compose --profile setup run --rm observability-setup)."
fi
# --remove-orphans : retire les conteneurs de services qui ne font plus partie de la pile (ex. Kibana et Filebeat,
# remplacés par Loki et Alloy) ; leurs volumes et données sont conservés.
docker compose up -d --quiet-pull --remove-orphans || die "démarrage incomplet (docker compose ps ; docker compose logs)." 
wait_healthy api 300 || die "l'api ne devient pas saine (cause et remède ci-dessus ; docker compose logs api)."
ok "api saine"
for s in storage-mounter ffmpeg-launcher; do wait_healthy "$s" 180 && ok "$s sain" || warn "$s pas encore sain (docker compose logs $s)."; done
gf_api() {  # gf_api UTILISATEUR MOT_DE_PASSE MÉTHODE CHEMIN [JSON] : appel de l'API de Grafana DANS son conteneur ;
  # identifiants et corps passés par l'entrée standard (configuration curl), jamais en argument.
  local esc_u esc_p cfg
  esc_u=${1//\\/\\\\}; esc_u=${esc_u//\"/\\\"}; esc_p=${2//\\/\\\\}; esc_p=${esc_p//\"/\\\"}
  cfg="user = \"$esc_u:$esc_p\""
  if [ -n "${5:-}" ]; then local d=${5//\\/\\\\}; d=${d//\"/\\\"}; cfg+=$'\n'"data = \"$d\""$'\n'"header = \"Content-Type: application/json\""; fi
  printf '%s\n' "$cfg" | docker compose exec -T grafana curl -s -K - -X "$3" -w '\n%{http_code}' "http://localhost:3000$4" 2>/dev/null
}
json_str() { local v=${1//\\/\\\\}; v=${v//\"/\\\"}; printf '"%s"' "$v"; }
if [ "$GF_APPLY" = 1 ]; then
  wait_healthy grafana 180 || die "Grafana ne devient pas sain : identifiants non modifiés (docker compose logs grafana)."
  NEW_PASS=$(cat "$GF_SECRET"); NEW_USER=$(env_get GRAFANA_ADMIN_USER)
  gf_restore() { gf_write_secret "$GF_OLD_PASS"; env_set GRAFANA_ADMIN_USER "$GF_OLD_USER"; docker compose up -d grafana >/dev/null 2>&1 || true; }
  ME=$(gf_api "$GF_OLD_USER" "$GF_OLD_PASS" GET /api/user)
  if [ "${ME##*$'\n'}" != 200 ]; then
    gf_restore; die "anciens identifiants Grafana refusés (HTTP ${ME##*$'\n'}) : rien n'a été modifié. Mot de passe oublié : voir docs/installation.md, « Grafana »."
  fi
  UID_GF=$(printf '%s' "$ME" | grep -o '"id":[0-9]*' | head -n1 | cut -d: -f2)
  EMAIL=$(printf '%s' "$ME" | grep -o '"email":"[^"]*"' | head -n1 | cut -d'"' -f4)
  R=$(gf_api "$GF_OLD_USER" "$GF_OLD_PASS" PUT "/api/admin/users/$UID_GF/password" "{\"password\":$(json_str "$NEW_PASS")}")
  [ "${R##*$'\n'}" = 200 ] || { gf_restore; die "mot de passe Grafana non modifié (HTTP ${R##*$'\n'}) : anciens identifiants conservés."; }
  if [ "$NEW_USER" != "$GF_OLD_USER" ]; then
    R=$(gf_api "$GF_OLD_USER" "$NEW_PASS" PUT "/api/users/$UID_GF" "{\"login\":$(json_str "$NEW_USER"),\"name\":$(json_str "$NEW_USER"),\"email\":$(json_str "${EMAIL:-$NEW_USER@localhost}")}")
    [ "${R##*$'\n'}" = 200 ] || warn "nom de l'administrateur Grafana non modifié (HTTP ${R##*$'\n'}) : connexion avec « $GF_OLD_USER » et le nouveau mot de passe."
  fi
  R=$(gf_api "$NEW_USER" "$NEW_PASS" GET /api/user)
  if [ "${R##*$'\n'}" = 200 ]; then ok "identifiants Grafana modifiés et vérifiés (connexion de « $NEW_USER »)"
  else warn "connexion de « $NEW_USER » refusée après modification (HTTP ${R##*$'\n'}) : voir docs/installation.md, « Grafana »."; fi
  NEW_PASS= GF_OLD_PASS=
fi
# Transcodage GPU : même vérification que les jobs (le lanceur crée un conteneur de job muni du GPU et encode en
# h264_nvenc). Le jeton du lanceur est lu dans le conteneur, jamais passé en argument ni affiché.
NVENC_RESULT=
if [ "$GPU_MODE" != off ]; then
  NVENC_RESULT=$(docker compose exec -T ffmpeg-launcher python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8090/nvenc?refresh=true",
                             headers={"Authorization": "Bearer " + os.environ["LAUNCHER_TOKEN"]})
s = json.load(urllib.request.urlopen(req, timeout=120))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))' 2>/dev/null || echo "NON vérification impossible (docker compose logs ffmpeg-launcher)")
  case "$NVENC_RESULT" in
    OUI*) ok "transcodage GPU vérifié : encodage d'essai h264_nvenc réussi dans un conteneur de job — jobs proxy en « NVENC (NVIDIA) »" ;;
    *) if [ "$GPU_STATE" = ready ]; then warn "GPU configuré mais NVENC inutilisable dans les conteneurs de job : ${NVENC_RESULT#NON } — transcodage CPU."
       else ok "transcodage CPU (« mode actuel (sans NVIDIA) ») : ${NVENC_RESULT#NON }"; fi ;;
  esac
fi
# Contrôle PAD « Send to » : analyse EBU R 103 d'essai sur GPU (OpenCL) dans un conteneur de job, résultat vérifié.
OPENCL_RESULT=
if [ "$GPU_MODE" != off ]; then
  OPENCL_RESULT=$(docker compose exec -T ffmpeg-launcher python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8090/opencl?refresh=true",
                             headers={"Authorization": "Bearer " + os.environ["LAUNCHER_TOKEN"]})
s = json.load(urllib.request.urlopen(req, timeout=120))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))' 2>/dev/null || echo "NON vérification impossible (docker compose logs ffmpeg-launcher)")
  case "$OPENCL_RESULT" in
    OUI*) ok "contrôle PAD sur GPU vérifié : analyse EBU R 103 d'essai OpenCL réussie dans un conteneur de job (résultat contrôlé)" ;;
    *) if [ "$GPU_STATE" = ready ]; then warn "GPU configuré mais OpenCL inutilisable dans les conteneurs de job : ${OPENCL_RESULT#NON } — contrôle PAD sur CPU."
       else ok "contrôle PAD (EBU R 103) sur CPU : ${OPENCL_RESULT#NON }"; fi ;;
  esac
fi
# Transcription Whisper : GPU NVIDIA obligatoire, vérifié par une transcription d'essai (CUDA) dans un conteneur de job.
CUDA_RESULT=
if [ "$GPU_MODE" != off ]; then
  CUDA_RESULT=$(docker compose exec -T ffmpeg-launcher python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8090/cuda?refresh=true",
                             headers={"Authorization": "Bearer " + os.environ["LAUNCHER_TOKEN"]})
s = json.load(urllib.request.urlopen(req, timeout=240))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))' 2>/dev/null || echo "NON vérification impossible (docker compose logs ffmpeg-launcher)")
  case "$CUDA_RESULT" in
    OUI*) ok "transcription Whisper sur GPU vérifiée : transcription d'essai CUDA réussie dans un conteneur de job" ;;
    *) warn "transcription Whisper indisponible, GPU NVIDIA obligatoire : ${CUDA_RESULT#NON }" ;;
  esac
fi
if [ "$WITH_LOGS" = 1 ]; then
  wait_healthy loki 180 && ok "Loki sain (rétention $(env_get LOGS_RETENTION_DAYS) j)" || warn "Loki pas encore sain (docker compose logs loki)."
  # Logs reçus : services connus de Loki ; avec la supervision, la même requête passe par Grafana (source mam-loki),
  # le mot de passe admin restant dans le conteneur Grafana.
  LOGS_SEEN=
  for _ in $(seq 1 20); do
    if [ "$WITH_MON" = 1 ]; then
      LOGS_SEEN=$(gf_api "$(env_get GRAFANA_ADMIN_USER)" "$(cat "$GF_SECRET" 2>/dev/null)" GET "/api/datasources/proxy/uid/mam-loki/loki/api/v1/label/service/values" | head -n1)
    else
      LOGS_SEEN=$(docker compose exec -T loki wget -q -O - "http://localhost:3100/loki/api/v1/label/service/values" 2>/dev/null || true)
    fi
    [[ "$LOGS_SEEN" == *'"api"'* ]] && break
    sleep 3
  done
  if [[ "$LOGS_SEEN" == *'"api"'* ]]; then
    ok "logs reçus$([ "$WITH_MON" = 1 ] && echo " dans Grafana (Loki)") : $(printf '%s' "$LOGS_SEEN" | grep -o '"data":\[[^]]*\]' | sed 's/"data":\[//; s/\]//; s/"//g; s/,/, /g')"
  else
    warn "aucun log de l'api visible dans Loki pour l'instant (docker compose logs alloy loki)."
  fi
fi

# =========================================================================================================
step "Vérification"
PORT=$(env_get MAM_API_PORT); BASE="http://127.0.0.1:$PORT"
[ "$(env_get MAM_API_BIND)" = 0.0.0.0 ] || [ "$(env_get MAM_API_BIND)" = 127.0.0.1 ] || BASE="http://$(env_get MAM_API_BIND):$PORT"
curl -fsS "$BASE/health" >/dev/null && ok "/health" || die "/health ne répond pas sur $BASE."
READY=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/ready")
[ "$READY" = 200 ] && ok "/ready (base, Redis, stockage objet)" || warn "/ready répond $READY (curl $BASE/ready pour le détail)."
NOTRUN=$(docker compose ps --format '{{.Service}} {{.State}}' | awk '$2 != "running" {print $1}' | tr '\n' ' ')
[ -z "$NOTRUN" ] && ok "tous les services tournent" || warn "services arrêtés : $NOTRUN"
SETUP=$(curl -fsS "$BASE/setup/status" 2>/dev/null || echo '{}')

# =========================================================================================================
PUB=$(env_get MAM_API_BIND); [ "$PUB" = 0.0.0.0 ] && PUB=$HOST_IP
printf '\n\033[1mTheia est installé.\033[0m  Interface : http://%s:%s/\n' "$PUB" "$PORT"
if [[ "$SETUP" == *'"needs_setup":true'* ]]; then
  printf '  → Premier démarrage : ouvrir http://%s:%s/#/setup pour créer le compte administrateur.\n' "$PUB" "$PORT"
  printf "    (page disponible uniquement tant qu'aucun administrateur n'existe ; aucun mot de passe par défaut)\n"
  # Code d'installation : prouve que la personne qui crée le premier administrateur a accès au serveur.
  CODE=$(docker compose exec -T api python -m mam.cli setup-code 2>/dev/null || true)
  if [ -n "$CODE" ]; then printf "    Code d'installation à saisir sur cette page : %s\n" "$CODE"
  else printf "    Code d'installation : docker compose exec api python -m mam.cli setup-code\n"; fi
fi
DOCS_OK=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/docs" || true)
printf '\nAccès :\n'
printf '  - Interface        http://%s:%s/\n' "$PUB" "$PORT"
if [ "$WITH_SWAGGER" = 1 ]; then
  printf '  - Swagger (API)    http://%s:%s/docs   (schéma : /openapi.json ; chaque appel exige une connexion)%s\n' "$PUB" "$PORT" \
    "$([ "$DOCS_OK" = 200 ] || echo " — ATTENTION : /docs répond $DOCS_OK")"
fi
if [ "$WITH_LOGS" = 1 ] || [ "$WITH_MON" = 1 ]; then
  CB=$(env_get CONSOLES_BIND); CH=127.0.0.1
  case "$CB" in 0.0.0.0) CH=$HOST_IP ;; 127.0.0.1) ;; *) CH=$CB ;; esac
  [ "$WITH_MON" = 1 ] && printf '  - Grafana          http://%s:3000  compte %s, mot de passe défini à l'"'"'installation (%s) ; tableaux de bord et alertes provisionnés\n' "$CH" "$(env_get GRAFANA_ADMIN_USER)" "$GF_SECRET"
  [ "$WITH_MON" = 1 ] && [ "$WITH_LOGS" = 1 ] && printf '  - Logs             http://%s:3000/d/mam-logs  (Grafana, « Theia — Logs » : service, niveau, environnement, texte ; rétention %s j)\n' "$CH" "$(env_get LOGS_RETENTION_DAYS)"
  if [ "$CB" = 127.0.0.1 ]; then
    T=""; [ "$WITH_MON" = 1 ] && T+=" -L 3000:127.0.0.1:3000"
    printf '    Consoles sur la boucle locale du serveur (--consoles-bind 127.0.0.1) ; depuis un poste : ssh%s %s@%s\n' "$T" "$(id -un)" "$PUB"
  else
    for pc in "3000:grafana:$WITH_MON"; do
      IFS=: read -r cp cs cw <<<"$pc"; [ "$cw" = 1 ] || continue
      code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$cp/" || true)
      case "$code" in 200|302|401) ;; *) warn "$cs ne répond pas sur le port $cp (code $code) : docker compose logs $cs" ;; esac
    done
    [ "$WITH_MON" = 1 ] && MANUAL+=("Pare-feu : Grafana (3000/tcp) est ouvert au réseau local, sans TLS ; ne l'autoriser que depuis le réseau local, jamais depuis Internet (ou --consoles-bind 127.0.0.1).")
  fi
fi
case "$GPU_STATE:$NVENC_RESULT" in
  off:*) printf '  - Transcodage      CPU (--no-gpu)\n' ;;
  *:OUI*) printf '  - Transcodage      GPU NVIDIA vérifié (NVENC, décodage NVDEC et filtres CUDA des sources 4:2:0), retour au CPU automatique\n' ;;
  *) printf '  - Transcodage      CPU (aucun GPU NVIDIA utilisable)\n' ;;
esac
case "$GPU_STATE:$OPENCL_RESULT" in
  off:*) printf '  - Contrôle PAD     EBU R 103 sur CPU (--no-gpu)\n' ;;
  *:OUI*) printf '  - Contrôle PAD     EBU R 103 sur GPU NVIDIA (OpenCL) vérifié, retour au CPU automatique\n' ;;
  *) printf '  - Contrôle PAD     EBU R 103 sur CPU (aucun GPU OpenCL utilisable)\n' ;;
esac
case "$GPU_STATE:$CUDA_RESULT" in
  off:*) printf '  - Transcription    indisponible (--no-gpu ; Whisper exige un GPU NVIDIA)\n' ;;
  *:OUI*) printf '  - Transcription    Whisper sur GPU NVIDIA (CUDA) vérifiée\n' ;;
  *) printf '  - Transcription    indisponible (Whisper exige un GPU NVIDIA détecté)\n' ;;
esac
printf '  - FFmpeg           %s CPU par conteneur, %s place(s) (réglable : --ffmpeg-cpus ; Paramètres → Contrôle PAD)\n' \
  "$(env_get FFMPEG_CONTAINER_CPUS)" "$FF_PLACES"
printf '\nÀ faire à la main :\n'
[ "$(env_get MAM_API_BIND)" = 0.0.0.0 ] && MANUAL+=("Pare-feu : autoriser $PORT/tcp depuis le réseau local seulement (non fait par le script). Pas de TLS : ne pas exposer à Internet.")
[ "$(env_get INGEST_BIND)" = 0.0.0.0 ] && MANUAL+=("Ingest SRT : ouvrir $(env_get INGEST_PORT_MIN)-$(env_get INGEST_PORT_MAX)/udp au pare-feu pour les émetteurs.")
if docker volume inspect mam_filebeatdata >/dev/null 2>&1; then
  MANUAL+=("Ancienne pile de logs Elastic : données conservées. Inventaire : scripts/elastic-logs-cleanup.sh ; suppression (anciens logs, index Kibana) : --apply ; volume mam_filebeatdata (positions de Filebeat) : docker volume rm mam_filebeatdata.")
fi
MANUAL+=("Sauvegardes : planifier scripts/backup.sh (cron) et copier ~/mam-backups hors du serveur.")
MANUAL+=("Copier .env en lieu sûr (gestionnaire de secrets) : sans lui, la base et les médias sont inaccessibles.")
for m in "${MANUAL[@]}"; do printf '  - %s\n' "$m"; done
if [ "${#WARNINGS[@]}" -gt 0 ]; then printf '\nAvertissements :\n'; for w in "${WARNINGS[@]}"; do printf '  - %s\n' "$w"; done; fi
