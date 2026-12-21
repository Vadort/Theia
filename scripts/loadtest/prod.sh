#!/usr/bin/env bash
# Test de charge contre un Theia EN SERVICE, données de test isolées puis supprimées (décision explicite d'exploitation).
#
#   SSH_ASKPASS=… scripts/loadtest/prod.sh --host 192.0.2.10 --confirm-production 192.0.2.10 \
#       [--users 50] [--media 20] [--ingests 2] [--ramp 120] [--steady 360] [--down 60] [--budget-gb 3] [--min-free-gb 8] [--out DOSSIER]
#
# La charge (utilisateurs virtuels, émetteurs SRT, médias de test) est générée depuis CE poste : le serveur ne porte
# que la charge réelle. Sur le serveur : comptes « loadtest-* » et dossier « LOADTEST » créés dans le conteneur api
# (mots de passe aléatoires transmis par SSH, jamais écrits), relevés en lecture (conteneurs, hôte, PostgreSQL,
# Prometheus). À la fin — aussi après un échec ou Ctrl+C — suppression des seuls éléments créés par le test (marqués,
# créés après le début du test, listés), puis vérification : médias, fichiers et comptes préexistants intacts.
# Seul reste le journal d'audit (non effaçable par conception) : événements loadtest_prepared / loadtest_purged.
set -euo pipefail
cd "$(dirname "$0")/../.."
HOST="" CONFIRM="" USERS=50 MEDIA=20 INGESTS=2 RAMP=120 STEADY=360 DOWN=60 BUDGET_GB=3 MIN_FREE_GB=8
OUT=${LOADTEST_OUT:-$PWD/loadtest-results-prod}
while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST=$2; shift ;; --confirm-production) CONFIRM=$2; shift ;;
    --users) USERS=$2; shift ;; --media) MEDIA=$2; shift ;; --ingests) INGESTS=$2; shift ;;
    --workflows) WFS=$2; shift ;; --wf-whisper) WF_WHISPER=$2; shift ;; --wf-drain) WF_DRAIN=$2; shift ;; --wf-subclips) WF_SUB=$2; shift ;;
    --ramp) RAMP=$2; shift ;; --steady) STEADY=$2; shift ;; --down) DOWN=$2; shift ;;
    --budget-gb) BUDGET_GB=$2; shift ;; --min-free-gb) MIN_FREE_GB=$2; shift ;; --out) OUT=$2; shift ;;
    *) echo "option inconnue : $1" >&2; exit 2 ;;
  esac
  shift
done
mkdir -p "$OUT"; : > "$OUT/run.log"
log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$OUT/run.log"; }
die() { log "REFUS : $*"; exit 3; }
[ -n "$HOST" ] && [ "$CONFIRM" = "$HOST" ] || die "--confirm-production doit répéter --host (cible en service : décision explicite)"
[ -n "${SSH_ASKPASS:-}" ] || die "SSH_ASKPASS non défini (accès SSH au serveur)"
R() { setsid -w ssh -o BatchMode=no -o ConnectTimeout=10 "mam@$HOST" "$@"; }
rpy() {   # rpy JSON : action dans le conteneur api (stdin : ARGS + script) ; sortie JSON sur stdout
  { printf 'ARGS = %s\n' "$1"; cat scripts/loadtest/remote_admin.py; } | R 'cd ~/mam && docker compose exec -T api python -' 2>>"$OUT/remote.err" | tail -n 1
}
WORK=$(mktemp -d /tmp/mamload-prod.XXXXXX); chmod 700 "$WORK"; mkdir -p "$WORK/media"
STOP="$WORK/STOP"
BASE="http://$HOST:8000"

# --- 1. Vérifications et état initial (lecture seule) ----------------------------------------------------------
curl -fs -m 5 "$BASE/health" >/dev/null || die "API $BASE injoignable"
command -v ffmpeg >/dev/null || die "ffmpeg absent de ce poste"
REMOTE_ROOT=$(R 'df -B1 --output=avail / | tail -1' | tr -d ' ')
BUDGET=$((BUDGET_GB * 1024 ** 3)); MIN_FREE=$((MIN_FREE_GB * 1024 ** 3))
LIMIT=$(( REMOTE_ROOT - BUDGET > MIN_FREE ? REMOTE_ROOT - BUDGET : MIN_FREE ))
[ "$REMOTE_ROOT" -gt $((LIMIT + 1024 ** 3)) ] || die "espace libre du serveur insuffisant ($((REMOTE_ROOT / 1024 ** 3)) Go)"
log "serveur $HOST : $REMOTE_ROOT octets libres ; arrêt du test si < $LIMIT (budget $BUDGET_GB Go, minimum $MIN_FREE_GB Go)"
rpy '{"action": "snapshot"}' > "$OUT/baseline.json"
python3 - "$OUT/baseline.json" <<'EOF' || die "état initial illisible ou restes d'un test précédent (voir baseline.json)"
import json, sys
b = json.load(open(sys.argv[1]))
left = b["loadtest_leftovers"]
assert not any(left.values()), left
print(f"état initial : {b['assets']} médias, {b['s3_objects']} objets ({b['s3_bytes']} octets), {b['users']} comptes, {b['recordings']} enregistrements")
EOF
SINCE=$(python3 -c "import json; print(json.load(open('$OUT/baseline.json'))['server_now'])")
# Ports SRT libres : ceux de la plage publiée non attribués à une source existante
USED=$(R 'cd ~/mam && docker compose exec -T postgres sh -c "psql -U \$POSTGRES_USER -d \$POSTGRES_DB -Atc \"select listen_port from ingest_sources where listen_port is not null\""' 2>/dev/null | tr '\n' ' ')
PORTS=$(python3 -c "used={int(x) for x in '$USED'.split()}; free=[p for p in range(9000, 9004) if p not in used]; print(','.join(map(str, free[:$INGESTS])))")
[ "$(echo "$PORTS" | tr ',' '\n' | grep -c .)" -eq "$INGESTS" ] || die "pas assez de ports SRT libres (utilisés : $USED)"
log "ports SRT de test : $PORTS (utilisés par des sources existantes : ${USED:-aucun})"

# --- 2. Comptes et dossier de test ------------------------------------------------------------------------------
ADMIN_PW=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))"); OP_PW=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
PIDS=()
cleanup() {
  local code=$?
  set +e
  trap - EXIT INT TERM
  touch "$STOP"
  log "nettoyage (code $code) : arrêt des générateurs et des relevés, suppression des données de test"
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  # Relevés : connexions SSH locales puis boucles distantes (marquées « mamload-sampler »), arrêtées explicitement ;
  # « [m] » : le motif ne correspond pas à la commande pkill elle-même.
  pkill -f "[s]sh .*mam@$HOST.*mamload-sampler" 2>/dev/null
  R 'pkill -u "$(id -u)" -f "[m]amload-sampler"; true' 2>/dev/null
  pgrep -f "^ffmpeg .*srt://$HOST:" | xargs -r kill 2>/dev/null
  # Réceptions de test encore en cours ou en finalisation : attendues (2 min au plus), sinon leur média serait créé
  # après la suppression.
  for _ in $(seq 1 24); do
    n=$(R 'cd ~/mam && docker compose exec -T postgres sh -c "psql -U \$POSTGRES_USER -d \$POSTGRES_DB -Atc \"select count(*) from ingest_recordings where source_name like '"'"'LOADTEST%'"'"' and status in ('"'"'receiving'"'"', '"'"'finalizing'"'"')\""' 2>/dev/null | tr -d ' ')
    [ "${n:-0}" = 0 ] && break
    log "attente de $n réception(s) de test en cours de finalisation"
    sleep 5
  done
  local created='{}'
  [ -s "$OUT/created.json" ] && created=$(cat "$OUT/created.json")
  local folder; folder=$(python3 -c "import json; print(json.load(open('$OUT/preset.json'))['folder_id'])" 2>/dev/null || echo "")
  rpy "{\"action\": \"purge\", \"since\": \"$SINCE\", \"folder_id\": \"$folder\", \"created\": $created}" > "$OUT/purge.json"
  log "suppression : $(cat "$OUT/purge.json")"
  sleep 20                                                   # synchronisation Elasticsearch, fin des tâches en file
  rpy "{\"action\": \"verify\", \"created\": $created, \"baseline\": $(cat "$OUT/baseline.json")}" > "$OUT/verify.json"
  local free1; free1=$(R 'df -B1 --output=avail / | tail -1' | tr -d ' ')
  python3 - "$OUT/verify.json" "$REMOTE_ROOT" "$free1" <<'EOF' | tee -a "$OUT/run.log"
import json, sys
v = json.load(open(sys.argv[1])); before, after = int(sys.argv[2]), int(sys.argv[3])
problems = [k for k in ("folder", "folders_left", "users", "sources", "recordings", "test_assets_left", "test_s3_keys_left", "preexisting_s3_missing", "sessions_left") if v.get(k)]
if not v.get("preexisting_assets_same"):
    problems.append("preexisting_assets_same")
print("vérification : " + ("aucun reste du test ; médias et fichiers préexistants intacts" if not problems else f"PROBLÈMES : {problems}"))
print(f"espace libre du serveur : avant {before}, après {after} octets (écart {(before - after) / 1024 ** 2:.0f} Mio) ; "
      f"stockage objet : {v['s3_bytes_before']} → {v['s3_bytes']} octets ; nouveaux objets hors test : {len(v['s3_new_keys'])}")
EOF
  [ -f "$OUT/remote.err" ] && sed -i -E "s/$ADMIN_PW/***/g; s/$OP_PW/***/g" "$OUT/remote.err"
  rm -rf "$WORK"
  exit "$code"
}
trap cleanup EXIT
trap 'log "interruption"; exit 130' INT TERM
rpy "{\"action\": \"prepare\", \"ops\": 10, \"admin_pw\": \"$ADMIN_PW\", \"op_pw\": \"$OP_PW\"}" > "$OUT/preset.json"
python3 -c "import json; d=json.load(open('$OUT/preset.json')); assert d.get('folder_id'), d" || die "préparation refusée : $(cat "$OUT/preset.json") $(tail -3 "$OUT/remote.err")"
log "comptes de test et dossier LOADTEST créés"

# --- 3. Relevés du serveur (lecture) ----------------------------------------------------------------------------
( echo "t,name,cpu_pct,mem_bytes,mem_limit,net_rx,net_tx,blk_read,blk_write"
  R ': mamload-sampler; for i in $(seq 1 720); do [ -d /proc/$PPID ] || break; t=$(date +%s); docker stats --no-stream --format "$t {{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.NetIO}},{{.BlockIO}}"; sleep 3; done' 2>/dev/null \
    | while read -r t rest; do echo "$rest" | python3 scripts/loadtest/parse_stats.py "$t"; done ) > "$OUT/containers.csv" &
PIDS+=($!)
( echo "t,load1,mem_avail_kb,disk_avail,disk_read_sectors,disk_write_sectors,disk_io_ms"
  R 'dev=$(lsblk -no PKNAME $(findmnt -no SOURCE /) 2>/dev/null | head -1); dev=${dev:-sda}; : mamload-sampler; for i in $(seq 1 1200); do [ -d /proc/$PPID ] || break; read l1 _ < /proc/loadavg; m=$(awk "/MemAvailable/ {print \$2}" /proc/meminfo); a=$(df -B1 --output=avail / | tail -1 | tr -d " "); d=$(awk -v d=$dev "\$3 == d {print \$6\",\"\$10\",\"\$13}" /proc/diskstats); echo "$(date +%s),$l1,$m,$a,$d"; sleep 5; done' 2>/dev/null \
    | while IFS= read -r line; do
        echo "$line"
        a=$(echo "$line" | cut -d, -f4)
        if [ -n "$a" ] && [ "$a" -lt "$LIMIT" ] 2>/dev/null; then touch "$STOP"; echo "LIMITE DE STOCKAGE ATTEINTE sur le serveur ($a < $LIMIT)" >> "$OUT/run.log"; fi
      done ) > "$OUT/host.csv" &
PIDS+=($!)
( echo "t,connections,active,waiting_lock,xact_commit,xact_rollback,blks_read,blks_hit,tup_returned,tup_fetched,tup_inserted,tup_updated,longest_active_ms"
  R 'cd ~/mam && : mamload-sampler; for i in $(seq 1 1200); do [ -d /proc/$PPID ] || break; docker compose exec -T postgres sh -c "psql -U \$POSTGRES_USER -d \$POSTGRES_DB -AtF, -c \"SELECT extract(epoch FROM now())::bigint, (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()), (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = '"'"'active'"'"'), (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = '"'"'Lock'"'"'), xact_commit, xact_rollback, blks_read, blks_hit, tup_returned, tup_fetched, tup_inserted, tup_updated, coalesce((SELECT max(extract(epoch FROM now() - query_start) * 1000)::bigint FROM pg_stat_activity WHERE datname = current_database() AND state = '"'"'active'"'"' AND pid <> pg_backend_pid()), 0) FROM pg_stat_database WHERE datname = current_database()\""; sleep 5; done' 2>/dev/null ) > "$OUT/postgres.csv" &
PIDS+=($!)

# --- 4. Scénario ------------------------------------------------------------------------------------------------
T_START=$(date +%s)
log "scénario : $USERS utilisateurs virtuels, $MEDIA médias, $INGESTS ingest SRT ; montée $RAMP s, palier $STEADY s, arrêt $DOWN s"
LOADTEST_ADMIN_PW="$ADMIN_PW" LOADTEST_OP_PW="$OP_PW" LOADTEST_STOP="$STOP" LOADTEST_WORK="$WORK" \
  python3 scripts/loadtest/loadtest.py --base "$BASE" --allow-host "$HOST" --srt-host "$HOST" --preset "$OUT/preset.json" \
  --out "$OUT" --users "$USERS" --media "$MEDIA" --ingests "$INGESTS" --ingest-ports "$PORTS" \
  --ramp "$RAMP" --steady "$STEADY" --down "$DOWN" \
  ${WFS:+--workflows "$WFS" --wf-whisper "${WF_WHISPER:-on}" --wf-drain "${WF_DRAIN:-900}" --wf-subclips "${WF_SUB:-0.33}"} 2>&1 | tee -a "$OUT/run.log"
T_END=$(date +%s)

# --- 5. Latences côté serveur (Prometheus) et journaux ----------------------------------------------------------
RANGE=$((T_END - T_START))
for q in \
  "p50|histogram_quantile(0.5, sum by (le, route) (increase(mam_http_request_duration_seconds_bucket{method=\"GET\"}[${RANGE}s])))" \
  "p95|histogram_quantile(0.95, sum by (le, route) (increase(mam_http_request_duration_seconds_bucket{method=\"GET\"}[${RANGE}s])))" \
  "p99|histogram_quantile(0.99, sum by (le, route) (increase(mam_http_request_duration_seconds_bucket{method=\"GET\"}[${RANGE}s])))" \
  "count|sum by (route, status) (increase(mam_http_requests_total[${RANGE}s]))" \
  "ffmpeg_p50|histogram_quantile(0.5, sum by (le, kind) (increase(mam_ffmpeg_job_duration_seconds_bucket[${RANGE}s])))" \
  "ffmpeg_p95|histogram_quantile(0.95, sum by (le, kind) (increase(mam_ffmpeg_job_duration_seconds_bucket[${RANGE}s])))" \
  "ffmpeg_jobs|sum by (kind, outcome) (increase(mam_ffmpeg_jobs_total[${RANGE}s]))" \
  "inflight_max|max_over_time(mam_http_requests_in_flight[${RANGE}s])" \
  "live_segments|sum(increase(mam_live_segments_published_total[${RANGE}s]))" \
  "tasks_p95|histogram_quantile(0.95, sum by (le, queue, type) (increase(mam_task_duration_seconds_bucket[${RANGE}s])))"; do
  name=${q%%|*}; expr=${q#*|}
  enc=$(python3 -c "import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))" "$expr")
  R "cd ~/mam && docker compose exec -T prometheus wget -qO- 'http://localhost:9090/api/v1/query?query=$enc&time=$T_END'" > "$OUT/prom_$name.json" 2>/dev/null || true
done
R "cd ~/mam && docker compose logs --no-color --since ${RANGE}s api ingest transcoder indexer ffmpeg-launcher 2>/dev/null" \
  | grep -iE '"level": ?"(warning|error|critical)"' | sed -E 's/(passphrase|password|token|secret)([^,]*)/\1=***/gI' | tail -n 400 > "$OUT/warnings.log" || true
log "scénario terminé ($RANGE s) ; résultats dans $OUT"
