# shellcheck shell=bash
# scripts/install.sh — options de la ligne de commande : lecture et contrôle des valeurs.
# Chargé par scripts/install.sh, jamais lancé seul.

# --- Options -----------------------------------------------------------------------------------------------
API_BIND= CONSOLES_BIND_OPT= API_PORT= STORAGE_ROOT= MAM_ENV_OPT= FFMPEG_MAX= FFMPEG_GPU_MAX= FFMPEG_CPUS_OPT= INGEST_BIND_OPT= MOS_BIND_OPT= INGEST_PORTS= PUBLIC_HOST=
GF_USER_OPT= GF_PASS_FILE= GF_RESET=0 MXL_OPT=
TF_USER_OPT= TF_PASS_FILE= TF_RESET=0
PROFILE= API_WORKERS_OPT= API_MEMORY_OPT= ES_HEAP_OPT= PG_MEMORY_OPT= MINIO_MEMORY_OPT= MINIO_DIR_OPT= MINIO_MAX_OPT=
FFMPEG_MAX_DEFAULTED=   # 1 : --ffmpeg-max non donné, 6 par worker par défaut avec plusieurs workers
PG_REPLICA_ANSWER=   # réponse à la question (auto ou off), pas une option
MODE_OPT= REPLICAS_OPT= WORKER_REPLICAS_OPT= WORKER_OPT= WORKERS=()
HTTPS_OPT= GRAFANA_HOST_OPT= TLS_CERT_OPT= TLS_KEY_OPT= HTTPS_IP_OPT=
OPT_LOGS= OPT_MON= OPT_SWAGGER= OPT_GPU= BUILD=1 START=1 YES=0 CHECK_ONLY=0
SETS=() SHOW_SETTINGS=0 SHOW_HARDWARE=0 PUBLIC_HOST_CLEAR=0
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
  "GUARDIAN_CPUS|--guardian-cpus|cpu|CPU du guetteur et du contrôle d'intégrité des médias"
  "GUARDIAN_MEMORY|--guardian-memory|mem|mémoire du guetteur et du contrôle d'intégrité (256m par défaut)"
  "FFMPEG_CONTAINER_MEMORY_LARGE|--whisper-memory|mem|mémoire d'un grand conteneur (3g par défaut)"
  "FFMPEG_CONTAINER_MEMORY_GPU|(question)|mem|mémoire de la transcription Whisper sur GPU (1536m par défaut)"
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
    --mos-bind) need_arg "$@"; MOS_BIND_OPT=$2; shift ;;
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
    --hardware) SHOW_HARDWARE=1 ;;
    -y|--yes) YES=1 ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help) cat scripts/lib/install/help.txt; exit 0 ;;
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
[ -z "$MOS_BIND_OPT" ] || is_ip "$MOS_BIND_OPT" || die "--mos-bind : adresse IPv4 attendue"
if [ -n "$INGEST_PORTS" ]; then
  [[ "$INGEST_PORTS" =~ ^([0-9]+)-([0-9]+)$ ]] || die "--ingest-ports : format MIN-MAX attendu (ex. 9000-9003)"
  IP_MIN=${BASH_REMATCH[1]} IP_MAX=${BASH_REMATCH[2]}
  is_port "$IP_MIN" && is_port "$IP_MAX" && [ "$IP_MIN" -le "$IP_MAX" ] && [ $((IP_MAX - IP_MIN)) -lt 64 ] \
    || die "--ingest-ports : plage invalide (1-65535, MIN ≤ MAX, 64 ports au plus)"
fi
# Profil de capacité : valeurs de départ, chaque option explicite l'emporte.
case "$PROFILE" in
  "") ;;
  standard) : "${FFMPEG_MAX:=4}" "${API_WORKERS_OPT:=2}" "${API_MEMORY_OPT:=1g}" "${ES_HEAP_OPT:=512m}" "${PG_MEMORY_OPT:=512m}" "${MINIO_MEMORY_OPT:=1638m}" ;;
  station)  : "${FFMPEG_MAX:=5}" "${API_WORKERS_OPT:=4}" "${API_MEMORY_OPT:=2g}" "${ES_HEAP_OPT:=1g}" "${PG_MEMORY_OPT:=1g}" "${MINIO_MEMORY_OPT:=1638m}" ;;
  auto) ;;                          # configuration conseillée pour le matériel détecté (hardware.sh)
  *) die "--profile : standard, station ou auto" ;;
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
# Conteneurs FFmpeg : 24 au plus par serveur, places GPU comprises ; --ffmpeg-max est le total des workers.
FFMPEG_NODE_MAX=24
ffmpeg_nodes() {   # workers donnés, sinon déjà en place, sinon ce serveur
  local n=${#WORKERS[@]} l
  if [ "$n" = 0 ] && [ "$MODE_OPT" != compose ]; then
    l=$(grep -h '^MAM_WORKERS=' deploy/swarm/local.override.env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true); n=$(wc -w <<< "$l")
  fi
  [ "$n" -ge 1 ] || n=1; echo "$n"
}
ffmpeg_max_ok() { [[ "$1" =~ ^[1-9][0-9]?$ ]] && [ "$1" -le $((FFMPEG_NODE_MAX * $(ffmpeg_nodes))) ]; }
[ -z "$FFMPEG_MAX" ] || ffmpeg_max_ok "$FFMPEG_MAX" || die "--ffmpeg-max : 1 à $((FFMPEG_NODE_MAX * $(ffmpeg_nodes))) (24 conteneurs au plus par serveur FFmpeg)"
[ -z "$FFMPEG_GPU_MAX" ] || { [[ "$FFMPEG_GPU_MAX" =~ ^(auto|[0-9]|10)$ ]] || die "--ffmpeg-gpu-max : auto ou 0 à 10"; }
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
  # Au-delà de 4 workers : non testé, refusé.
  [ ${#WORKERS[@]} -le 4 ] || die "--worker : 4 workers au plus"
  for _w in "${WORKERS[@]}"; do
    [[ "$_w" =~ ^([A-Za-z0-9._-]{1,32}@)?[A-Za-z0-9.-]{1,253}$ ]] || die "--worker : USER@HÔTE ou HÔTE attendu (ex. mam@192.168.1.83), reçu « $_w »"
  done
  [ "$(printf '%s\n' "${WORKERS[@]}" | sort -u | wc -l)" = ${#WORKERS[@]} ] || die "--worker : même worker indiqué deux fois"
  [ "$MODE_OPT" != compose ] || die "--worker exige le mode Swarm : incompatible avec --compose"
  MODE_OPT=swarm
  # Plusieurs workers : but = plus de transcodages en parallèle → 6 places par worker sauf --ffmpeg-max.
  if [ ${#WORKERS[@]} -ge 2 ] && [ -z "$FFMPEG_MAX" ]; then FFMPEG_MAX=$((6 * ${#WORKERS[@]})) FFMPEG_MAX_DEFAULTED=1; fi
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
