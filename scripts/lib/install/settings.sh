# shellcheck shell=bash
# scripts/install.sh — réglages : catalogue, --set, --settings, valeurs en place.
# Chargé par scripts/install.sh, jamais lancé seul.

# --- Réglages de l'application : options ci-dessus, --set CLÉ=VALEUR, ou questions au lancement ---------------
# Pour ne pas avoir à éditer .env (Compose) ni deploy/swarm/mam.env (Swarm) : le script y écrit lui-même les valeurs.
# Catalogue des réglages proposés au lancement : CLÉ|motif accepté|description.
SETTINGS=(
  "LOGS_RETENTION_DAYS|^[1-9][0-9]{0,3}$|logs dans Grafana / Loki, en jours"
  "AUDIT_RETENTION_DAYS|^[0-9]{1,4}$|journal d'audit (page Activité et Loki), en jours ; 0 = sans limite"
  "JOBS_RETENTION_DAYS|^[0-9]{1,4}$|jobs terminés (workflows et leurs fichiers, Send to, scans, proxys et vignettes : lignes de la page Jobs seulement), en jours ; 0 = conservés ; valeur de départ, à changer ensuite dans l'interface (Paramètres)"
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
  [POSTGRES_EFFECTIVE_CACHE_SIZE]=--pg-memory [MINIO_MEMORY]=--minio-memory [INGEST_BIND]=--ingest-bind [MOS_BIND]=--mos-bind
  [INGEST_PORT_MIN]=--ingest-ports [INGEST_PORT_MAX]=--ingest-ports [INGEST_PUBLIC_HOST]=--public-host
  [API_DOCS_ENABLED]=--no-swagger [MXL_DOMAIN]=--mxl-domain [GRAFANA_ADMIN_USER]=--grafana-user
  [API_REPLICAS]=--replicas [INDEXER_REPLICAS]=--worker-replicas [TRANSCODER_REPLICAS]=--worker-replicas [MAM_WORKERS]=--worker
  # Valeurs internes : les changer après l'installation couperait l'accès aux données (base, médias, index).
  [POSTGRES_DB]=- [POSTGRES_USER]=- [REDIS_URL]=- [ES_URL]=- [ES_USERNAME]=- [ES_INDEX_ALIAS]=- [S3_ENDPOINT_URL]=-
  [S3_BUCKET]=- [S3_REGION]=- [FFMPEG_RUNNER]=-
  [MINIO_MAX_SIZE]=--minio-max-size [MINIO_DATA_DIR]=--minio-dir
)
for _s in "${RESOURCES[@]}"; do MANAGED[${_s%%|*}]=$(cut -d'|' -f2 <<< "$_s"); done
MANAGED[FFMPEG_CONTAINER_MEMORY_GPU]=question MANAGED[POSTGRES_REPLICA]=question        # pas d'option : demandés au lancement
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
    [ "${MANAGED[$k]}" = question ] && die "--set $k : demandé au lancement du script (sans --yes)"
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
  "FFMPEG_MAX_CONTAINERS|FFMPEG_MAX|conteneurs FFmpeg sur processeur en même temps, 1 à 24 par serveur (total des workers)|4"
  "FFMPEG_MAX_GPU_CONTAINERS|FFMPEG_GPU_MAX|conteneurs FFmpeg sur GPU (NVENC) en plus, 0 à 10 ; un ingest en direct en garde un (auto : 6 si GPU NVIDIA, sinon 0)|auto"
  "FFMPEG_CPUS|FFMPEG_CPUS_OPT|CPU par conteneur FFmpeg : auto (CPU ÷ places, 1 à 8) ou 0.5 à 16 par pas de 0,5|auto"
  "ES_HEAP|ES_HEAP_OPT|tas Java d'Elasticsearch, ex. 1g (limite du conteneur : le double)|512m"
  "POSTGRES_MEMORY|PG_MEMORY_OPT|limite mémoire de PostgreSQL, ex. 1g (cache réglé en conséquence)|512m"
  "MINIO_MEMORY|MINIO_MEMORY_OPT|limite mémoire de MinIO, ex. 2g (défaut : 1,6 Go)|1638m"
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
gpu_places() {   # gpu_places auto|N : places GPU écrites (auto : 6 si le GPU n'est pas désactivé, sinon 0 ; le lanceur réduit si la mémoire du serveur ne suffit pas)
  if [ "$1" != auto ]; then printf '%s' "$1"
  elif [ "${GPU_MODE:-auto}" = off ]; then printf 0
  else printf 6; fi
}
setting_ok() { [[ "$2" =~ $(setting_field "$1" 2) ]]; }   # setting_ok CLÉ VALEUR
capacity_ok() {   # capacity_ok CLÉ VALEUR
  local mb
  case $1 in
    API_WORKERS) [[ "$2" =~ ^([1-9]|1[0-6])$ ]] ;;
    API_MEMORY) [ "$2" = auto ] || { mb=$(size_mb "$2") && [ "$mb" -ge 256 ] && [ "$mb" -le 65536 ]; } ;;
    FFMPEG_MAX_CONTAINERS) ffmpeg_max_ok "$2" ;;
    FFMPEG_MAX_GPU_CONTAINERS) [[ "$2" =~ ^(auto|[0-9]|10)$ ]] ;;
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
