#!/usr/bin/env bash
# Test de charge de Theia dans une pile JETABLE et ISOLÉE (projet Compose « mamload »), sur ce poste uniquement.
#
#   scripts/loadtest/run.sh [--users 50] [--workers 0] [--workflows 0] [--folders 1] [--media 20] [--ingests 2] [--ramp 120] [--steady 360] [--down 60]
#                           [--budget-gb 5] [--min-free-gb 20] [--out DOSSIER] [--work DOSSIER]
#
# Étapes : garde-fous (refus si la cible ressemble à la production ou à une pile en service) → espace disque mesuré
# et limite fixée → construction des images du code courant et démarrage de la pile de test → comptes de test,
# 20 médias de test, 2 sources SRT → montée en charge, palier, arrêt progressif (loadtest.py) avec relevés
# (conteneurs, hôte, PostgreSQL) → finalisation des ingest → nettoyage de TOUT ce que le test a créé (pile,
# volumes, images, conteneurs FFmpeg, fichiers générés), aussi après un échec ou une interruption (Ctrl+C) →
# vérification du nettoyage et espace disque avant / après.
#
# Ne touche à aucune autre pile Theia : rien n'est lu dans le .env du dépôt ; seuls les objets Docker nommés
# « mamload… » sont supprimés. Résultats (CSV/JSON, sans secret ni média) : --out (défaut : ./loadtest-results).
set -euo pipefail
cd "$(dirname "$0")/../.."
REPO=$(pwd)
PROJECT=mamload
USERS=50 MEDIA=20 INGESTS=2 RAMP=120 STEADY=360 DOWN=60 BUDGET_GB=5 MIN_FREE_GB=20
EXTRA=() MIN_MEM_GB=${LOADTEST_MIN_MEM_GB:-3}
OUT=${LOADTEST_OUT:-$REPO/loadtest-results} WORK=${LOADTEST_WORK:-}
API_PORT=18000 INGEST_MIN=19000 INGEST_MAX=19003
# Adresses des serveurs en service (refus si c'est ce poste) : LOADTEST_PROD_HOSTS, sinon le fichier local non
# versionné scripts/loadtest/prod-hosts.local (une ou plusieurs adresses séparées par des espaces).
PROD_HOSTS=${LOADTEST_PROD_HOSTS:-$(cat scripts/loadtest/prod-hosts.local 2>/dev/null || true)}
while [ $# -gt 0 ]; do
  case "$1" in
    --users) USERS=$2; shift ;; --media) MEDIA=$2; shift ;; --ingests) INGESTS=$2; shift ;;
    --ramp) RAMP=$2; shift ;; --steady) STEADY=$2; shift ;; --down) DOWN=$2; shift ;;
    --budget-gb) BUDGET_GB=$2; shift ;; --min-free-gb) MIN_FREE_GB=$2; shift ;;
    --out) OUT=$2; shift ;; --work) WORK=$2; shift ;;
    # options du scénario transmises telles quelles à loadtest.py (profil stress / spike / soak, seuils, réflexion)
    --profile|--think|--start-users|--step-users|--step-seconds|--max-users|--spike-base|--spike-peak|--spike-seconds|\
    --spike-uploads|--soak-seconds|--abort-error-pct|--abort-p95-ms|--health-fails|--workers|--folders|\
    --workflows|--wf-whisper|--wf-drain|--wf-subclips) EXTRA+=("$1" "$2"); shift ;;
    *) echo "option inconnue : $1" >&2; exit 2 ;;
  esac
  shift
done
log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$OUT/run.log"; }
die() { log "REFUS : $*"; exit 3; }
mkdir -p "$OUT"
: > "$OUT/run.log"

# --- 1. Garde-fous : environnement local isolé uniquement -------------------------------------------------------
[ -z "${DOCKER_HOST:-}" ] || die "DOCKER_HOST défini ($DOCKER_HOST) : Docker distant, pas ce poste"
[ "$(docker context show 2>/dev/null || echo default)" = default ] || die "contexte Docker non local : $(docker context show)"
for ip in $PROD_HOSTS; do
  if hostname -I 2>/dev/null | tr ' ' '\n' | grep -qx "$ip"; then die "ce poste porte l'adresse $ip (serveur de production)"; fi
done
# services qui lancent ou suivent des conteneurs FFmpeg (libellés partagés) ou publient le port de l'API
if docker ps --filter label=com.docker.compose.project=mam --format '{{.Label "com.docker.compose.service"}}' \
    | grep -qxE 'api|transcoder|ffmpeg-launcher|indexer|ingest'; then
  die "une pile Theia (projet « mam ») tourne sur ce poste : l'arrêter d'abord (conteneurs FFmpeg partagés par libellé)"
fi
if docker ps -a --filter label=com.docker.compose.project=$PROJECT --format '{{.Names}}' | grep -q .; then
  die "une pile « $PROJECT » existe déjà (test précédent non nettoyé ?) : docker compose -p $PROJECT down -v"
fi
if curl -fs -m 2 "http://127.0.0.1:$API_PORT/health" >/dev/null 2>&1; then die "le port $API_PORT répond déjà : cible inconnue"; fi
command -v ffmpeg >/dev/null || die "ffmpeg absent (sources SRT et médias de test)"
ffmpeg -hide_banner -protocols 2>/dev/null | grep -qx '  srt' || ffmpeg -hide_banner -protocols 2>/dev/null | grep -qw srt || die "ffmpeg sans SRT"

# --- 2. Espace disque et limite de stockage ---------------------------------------------------------------------
DOCKER_ROOT=$(docker info --format '{{.DockerRootDir}}')
avail() { df -B1 --output=avail "$1" | tail -1 | tr -d ' '; }
FREE0=$(avail "$DOCKER_ROOT")
BUDGET=$((BUDGET_GB * 1024 ** 3)); MIN_FREE=$((MIN_FREE_GB * 1024 ** 3))
LIMIT=$(( FREE0 - BUDGET > MIN_FREE ? FREE0 - BUDGET : MIN_FREE ))
[ "$FREE0" -gt $((LIMIT + 1024 ** 3)) ] || die "espace libre insuffisant ($((FREE0 / 1024 ** 3)) Go) pour un budget de $BUDGET_GB Go et un minimum de $MIN_FREE_GB Go"
log "espace libre avant ($DOCKER_ROOT) : $FREE0 octets ; arrêt du test si < $LIMIT octets (budget $BUDGET_GB Go, minimum $MIN_FREE_GB Go)"
echo "{\"free_before\": $FREE0, \"limit\": $LIMIT, \"budget\": $BUDGET, \"docker_root\": \"$DOCKER_ROOT\"}" > "$OUT/disk.json"
docker system df > "$OUT/docker-df-before.txt"
docker images -aq --no-trunc | sort -u > "$OUT/.images-before"     # images existantes : jamais supprimées

# --- 3. Environnement jetable (secrets générés, jamais versionnés) ----------------------------------------------
WORK=${WORK:-$(mktemp -d /tmp/mamload.XXXXXX)}
mkdir -p "$WORK/storages" "$WORK/media"
chmod 700 "$WORK"
STOP="$WORK/STOP"
rnd() { python3 -c "import secrets; print(secrets.token_urlsafe(24))"; }
PG_PW=$(rnd); S3_SECRET=$(rnd); ES_PW=$(rnd); ADMIN_PW=$(rnd); OP_PW=$(rnd)
FERNET=$(python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
ENVF="$WORK/loadtest.env"
umask 077
cat > "$ENVF" <<EOF
COMPOSE_PROJECT_NAME=$PROJECT
MAM_ENV=loadtest
POSTGRES_USER=loadtest
POSTGRES_PASSWORD=$PG_PW
POSTGRES_DB=loadtest
DATABASE_URL=postgresql+psycopg://loadtest:$PG_PW@postgres:5432/loadtest
REDIS_URL=redis://redis:6379/0
S3_ENDPOINT_URL=http://minio:9000
S3_ACCESS_KEY=loadtest-access
S3_SECRET_KEY=$S3_SECRET
S3_BUCKET=media
S3_REGION=us-east-1
ES_URL=http://elasticsearch:9200
ES_USERNAME=elastic
ES_PASSWORD=$ES_PW
ES_INDEX_ALIAS=mam-assets
SEARCH_BACKEND=elasticsearch
LOG_FORMAT=json
LOG_LEVEL=INFO
LAUNCHER_TOKEN=$(rnd)
MOUNTER_TOKEN=$(rnd)
MAM_SECRET_KEY=$FERNET
DOCKER_GID=$(stat -c %g /var/run/docker.sock)
STORAGE_HOST_ROOT=$WORK/storages
DB_BACKUP_HOST_ROOT=$WORK/DB_PGSQL
INGEST_PORT_MIN=$INGEST_MIN
INGEST_PORT_MAX=$INGEST_MAX
INGEST_BIND=127.0.0.1
INGEST_PUBLIC_HOST=127.0.0.1
INGEST_MAX_DURATION_SECONDS=1800
INGEST_MAX_BYTES=2147483648
LOGIN_MAX_FAILURES_IP=1000
# Transcodage sur CPU comme sur le serveur de production (sans GPU NVIDIA) : mesures représentatives.
FFMPEG_NVENC=off
LOADTEST_ENV_FILE=$ENVF
LOADTEST_API_PORT=$API_PORT
EOF
# Réglages supplémentaires de la pile testée (expériences : API_WORKERS, API_MEMORY, DB_POOL_SIZE…), un par ligne
# « NOM=valeur » dans LOADTEST_ENV_EXTRA ; seuls des noms en majuscules sont acceptés.
if [ -n "${LOADTEST_ENV_EXTRA:-}" ]; then
  while read -r kv; do
    [ -z "$kv" ] && continue
    [[ "$kv" =~ ^[A-Z][A-Z0-9_]*=[A-Za-z0-9._:/-]*$ ]] || die "réglage refusé : $kv"
    echo "$kv" >> "$ENVF"; log "réglage de la pile testée : $kv"
  done <<< "$LOADTEST_ENV_EXTRA"
fi
umask 022
DC=(docker compose -p "$PROJECT" --env-file "$ENVF" -f docker-compose.yml -f scripts/loadtest/compose.loadtest.yml)
export LOADTEST_ENV_FILE="$ENVF"

PIDS=()
log "arrêt d'urgence manuel à tout moment : Ctrl+C, ou touch $STOP (le nettoyage suit dans les deux cas)"
cleanup() {
  local code=$?
  set +e
  trap - EXIT INT TERM
  touch "$STOP" 2>/dev/null
  log "nettoyage (code $code) : arrêt des générateurs, des relevés et de la pile de test"
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  pkill -f "srt://127.0.0.1:1900[0-3]" 2>/dev/null          # sources SRT de test (ports de test uniquement)
  sleep 2
  "${DC[@]}" ps -a --format '{{.Name}} {{.State}}' > "$OUT/containers-before-cleanup.txt" 2>/dev/null
  "${DC[@]}" logs --no-color --since 60m api ingest transcoder indexer ffmpeg-launcher 2>/dev/null \
    | grep -iE '"level": ?"(warning|error|critical)"' | sed -E 's/(passphrase|password|token|secret)([^,]*)/\1=***/gI' \
    | tail -n 400 > "$OUT/warnings.log"
  # LOADTEST_KEEP_IMAGES=1 : images de test gardées pour enchaîner les profils d'une campagne (sinon ~10 min de
  # construction à chaque lancement) ; le dernier lancement, sans cette variable, les supprime.
  if [ "${LOADTEST_KEEP_IMAGES:-0}" = 1 ]; then RMI=(); else RMI=(--rmi local); fi
  "${DC[@]}" down -v --remove-orphans ${RMI[@]+"${RMI[@]}"} --timeout 30 >> "$OUT/run.log" 2>&1
  # conteneurs FFmpeg de jobs créés par le lanceur de test (image de test uniquement)
  docker ps -aq --filter ancestor=mamload-transcoder:latest | xargs -r docker rm -f >> "$OUT/run.log" 2>&1
  docker volume rm mamload_ingestwork mamload-ffmpeg-work >/dev/null 2>&1
  if [ "${LOADTEST_KEEP_IMAGES:-0}" != 1 ]; then
    docker image rm mamload-transcoder:latest >/dev/null 2>&1
    # images intermédiaires sans nom laissées par la construction de CE test (absentes avant) : supprimées
    comm -13 "$OUT/.images-before" <(docker images -aq --no-trunc --filter dangling=true | sort -u) \
      | xargs -r docker image rm >> "$OUT/run.log" 2>&1
  fi
  rm -f "$OUT/.images-before"
  rm -rf "$WORK"
  sleep 5
  docker system df > "$OUT/docker-df-after.txt"
  # Vérification : plus rien au nom du projet ; piles et volumes « mam » intacts
  local left
  left=$( { docker ps -a --filter label=com.docker.compose.project=$PROJECT --format 'conteneur {{.Names}}';
            docker volume ls --format '{{.Name}}' | grep -E "^$PROJECT" | sed 's/^/volume /';
            [ "${LOADTEST_KEEP_IMAGES:-0}" = 1 ] || docker images --format '{{.Repository}}:{{.Tag}}' | grep -E "^$PROJECT" | sed 's/^/image /';
            docker network ls --format '{{.Name}}' | grep -E "^$PROJECT" | sed 's/^/réseau /';
            [ -e "$WORK" ] && echo "dossier $WORK"; } )
  local free1; free1=$(avail "$DOCKER_ROOT")
  echo "{\"free_before\": $FREE0, \"free_after\": $free1, \"limit\": $LIMIT, \"left\": $(python3 -c 'import json,sys; print(json.dumps(sys.stdin.read().split("\n")[:-1] if sys.stdin else []))' <<< "$left"), \"mam_volumes_after\": $(docker volume ls --format '{{.Name}}' | grep -cE '^mam[_-]')}" > "$OUT/cleanup.json"
  if [ -n "$left" ]; then log "NETTOYAGE INCOMPLET : $left"; else log "nettoyage vérifié : aucun conteneur, volume, image, réseau ni fichier de test restant"; fi
  log "espace libre : avant $FREE0, après $free1 octets (écart $(( (FREE0 - free1) / 1024 ** 2 )) Mio)"
  exit "$code"
}
trap cleanup EXIT
trap 'log "interruption"; exit 130' INT TERM

# --- 4. Pile de test ------------------------------------------------------------------------------------------
log "construction des images du code courant ($(git rev-parse --short HEAD)) et démarrage de la pile « $PROJECT »"
"${DC[@]}" config -q
"${DC[@]}" build --quiet api >> "$OUT/run.log" 2>&1
"${DC[@]}" build --quiet transcoder indexer ingest search-sync ffmpeg-launcher >> "$OUT/run.log" 2>&1
"${DC[@]}" up -d --wait --wait-timeout 300 >> "$OUT/run.log" 2>&1 || { "${DC[@]}" ps >> "$OUT/run.log"; die "pile de test non démarrée (voir run.log)"; }
[ "$(docker exec ${PROJECT}-api-1 printenv MAM_ENV)" = loadtest ] || die "l'API démarrée n'est pas celle du test"
BASE="http://127.0.0.1:$API_PORT"
SETUP_CODE=$(docker exec ${PROJECT}-api-1 python -m mam.cli setup-code)     # code d'installation de CETTE pile (/setup)

# --- 5. Relevés : conteneurs, hôte, disque, PostgreSQL ----------------------------------------------------------
( echo "t,name,cpu_pct,mem_bytes,mem_limit,net_rx,net_tx,blk_read,blk_write"
  while [ ! -e "$STOP" ]; do
    t=$(date +%s)
    docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.NetIO}},{{.BlockIO}}' 2>/dev/null \
      | python3 "$REPO/scripts/loadtest/parse_stats.py" "$t"
    sleep 4
  done ) > "$OUT/containers.csv" 2>/dev/null &
PIDS+=($!)
DISK_DEV=$(lsblk -no PKNAME "$(df --output=source "$DOCKER_ROOT" | tail -1)" 2>/dev/null | head -1)
( echo "t,load1,mem_avail_kb,disk_avail,disk_read_sectors,disk_write_sectors,disk_io_ms"
  while [ ! -e "$STOP" ]; do
    a=$(avail "$DOCKER_ROOT")
    if [ "$a" -lt "$LIMIT" ]; then touch "$STOP"; echo "LIMITE DE STOCKAGE ATTEINTE ($a < $LIMIT) : arrêt du test" >> "$OUT/run.log"; fi
    read -r l1 _ < /proc/loadavg
    m=$(awk '/MemAvailable/ {print $2}' /proc/meminfo)
    # arrêt d'urgence : mémoire du poste presque épuisée (protège le poste, pas seulement la pile testée)
    if [ "$m" -lt $((MIN_MEM_GB * 1024 * 1024)) ]; then touch "$STOP"; echo "URGENCE : mémoire disponible $m Kio < $MIN_MEM_GB Gio : arrêt du test" >> "$OUT/run.log"; fi
    d=$(awk -v d="${DISK_DEV:-nvme0n1}" '$3 == d {print $6","$10","$13}' /proc/diskstats)
    echo "$(date +%s),$l1,$m,$a,$d"
    sleep 5
  done ) > "$OUT/host.csv" &
PIDS+=($!)
docker exec ${PROJECT}-postgres-1 psql -U loadtest -d loadtest -qc "CREATE EXTENSION IF NOT EXISTS pg_stat_statements; SELECT pg_stat_statements_reset();" >/dev/null
( echo "t,connections,active,waiting_lock,xact_commit,xact_rollback,blks_read,blks_hit,tup_returned,tup_fetched,tup_inserted,tup_updated,longest_active_ms,idle_in_tx"
  while [ ! -e "$STOP" ]; do
    docker exec ${PROJECT}-postgres-1 psql -U loadtest -d loadtest -AtF, -c "SELECT extract(epoch FROM now())::bigint,
      (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()),
      (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'active'),
      (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'),
      xact_commit, xact_rollback, blks_read, blks_hit, tup_returned, tup_fetched, tup_inserted, tup_updated,
      coalesce((SELECT max(extract(epoch FROM now() - query_start) * 1000)::bigint FROM pg_stat_activity
                WHERE datname = current_database() AND state = 'active' AND pid <> pg_backend_pid()), 0),
      (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state LIKE 'idle in transaction%')
      FROM pg_stat_database WHERE datname = current_database()" 2>/dev/null
    sleep 5
  done ) > "$OUT/postgres.csv" &
PIDS+=($!)
# CPU de chaque processus de l'API (répartition des connexions entre processus uvicorn) : temps CPU cumulé (ticks)
( echo "t,pid,ticks,threads,rss_kb"
  while [ ! -e "$STOP" ]; do
    docker exec ${PROJECT}-api-1 sh -c 'for d in /proc/[0-9]*; do c=$(tr "\0" " " < $d/cmdline 2>/dev/null);
      case "$c" in *python*) set -- $(sed "s/^.*) //" $d/stat); echo "$(date +%s),${d#/proc/},$(( ${12} + ${13} )),${18},$(awk "/VmRSS/ {print \$2}" $d/status)";; esac; done' 2>/dev/null
    sleep 5
  done ) > "$OUT/api-procs.csv" &
PIDS+=($!)

# --- 6. Scénario (comptes, médias, ingest SRT, utilisateurs virtuels) -------------------------------------------
log "scénario ${EXTRA[*]:-profil load} : $USERS utilisateurs virtuels, $MEDIA médias, $INGESTS ingest SRT ; montée $RAMP s, palier $STEADY s, arrêt $DOWN s"
LOADTEST_SETUP_CODE="$SETUP_CODE" LOADTEST_ADMIN_PW="$ADMIN_PW" LOADTEST_OP_PW="$OP_PW" LOADTEST_STOP="$STOP" LOADTEST_WORK="$WORK" \
  python3 scripts/loadtest/loadtest.py --base "$BASE" --out "$OUT" --users "$USERS" --media "$MEDIA" --ingests "$INGESTS" \
  --ramp "$RAMP" --steady "$STEADY" --down "$DOWN" --ingest-port "$INGEST_MIN" ${EXTRA[@]+"${EXTRA[@]}"} 2>&1 | tee -a "$OUT/run.log"

# --- 7. Statistiques PostgreSQL et métriques de l'API -----------------------------------------------------------
docker exec ${PROJECT}-postgres-1 psql -U loadtest -d loadtest -AF$'\t' -c "SELECT calls, round(total_exec_time::numeric,1) AS total_ms,
  round(mean_exec_time::numeric,2) AS mean_ms, round(max_exec_time::numeric,1) AS max_ms, rows,
  regexp_replace(left(query, 160), '\s+', ' ', 'g') FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 20" > "$OUT/pg_statements.tsv" 2>/dev/null
docker exec ${PROJECT}-postgres-1 psql -U loadtest -d loadtest -At -c "SELECT pg_database_size(current_database())" > "$OUT/pg_size.txt" 2>/dev/null
docker system df -v --format '{{json .}}' 2>/dev/null | python3 -c "
import json, sys
d = json.load(sys.stdin)
print(json.dumps([v for v in d.get('Volumes', []) if v.get('Name', '').startswith('$PROJECT')]))" > "$OUT/volumes.json" 2>/dev/null || true
log "scénario terminé ; résultats dans $OUT"
