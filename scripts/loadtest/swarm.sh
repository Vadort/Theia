#!/usr/bin/env bash
# Test de charge contre la pile Swarm EN SERVICE (pile « mam »), lancé SUR LE MANAGER ; données de test isolées puis
# supprimées (décision explicite d'exploitation). Équivalent Swarm de prod.sh (serveur Compose par SSH).
#
#   scripts/loadtest/swarm.sh --confirm-swarm mam [--profile load|spike] [--users 50] [--workers 0] [--workflows 0] [--folders 1] [--media 20] [--media-seconds 30] [--long-media 0] [--media-mix 10,60,600] [--upload-span 0] [--ingests 2]
#       [--ramp 120] [--steady 360] [--down 60] [--think 1,3] [--spike-base 50] [--spike-peak 600] [--spike-seconds 90]
#       [--spike-uploads 10] [--budget-gb 5] [--min-free-gb 20] [--out DOSSIER] [--base URL [--cacert CA]]
#
# - API : http://127.0.0.1:8000 (port publié en mode host sur le nœud app = ce manager) ; production HTTPS :
#   --base https://NOM (par Traefik ; certificat auto-signé : --cacert secrets/tls/ca.pem).
# - Ingest SRT : nœud étiqueté mam.ingest (adresse lue dans Swarm), ports 9000-9003 non attribués.
# - --workers N : N utilisateurs de plus qui travaillent (sous-dossiers, subclips, métadonnées, recherches) dans le
#   dossier de test ; sous-dossiers et subclips supprimés au nettoyage avec le reste.
# - --long-media N : N médias de 30 min parmi --media (un job de workflow chacun) ; --upload-span S : dépôts étalés sur S secondes.
# - --media-mix D1,D2… : durées (s) données tour à tour aux médias qui ne sont pas longs ; remplace --media-seconds pour eux.
# - --wf-masters (avec --workflows) : chaque format de « Fichier maître », « Assembler » et une EDL, un job à la fois.
#   Un serveur SFTP jetable (conteneur sur ce manager, port 2222) reçoit les paquets livrés et sert de watch folder distant ;
#   sa destination « LOADTEST SFTP » est retirée de Paramètres à la fin. --wf-teletext FICHIER.ts[,PAGE] : extraction du Teletext.
#   --wf-cases EXPRESSION : seulement ces cas, un tour (ex. "livrer|Teletext").
# - --features N : « tour des fonctions » toutes les N secondes (features.py) : droits, groupes, jetons, versions, archivage,
#   validation, déclencheurs, script, OCR… chaque résultat est vérifié.
#   --feature-cases EXPRESSION : seulement ces contrôles, un tour (ex. "archivage"). --feature-show N : archivages par workflow, N secondes pour regarder.
# - --streams rtmp,rtmps,rendezvous : flux continus de plus, à côté des --ingests SRT (RTMP, RTMPS, SRT en rendez-vous) ; émis de ce
#   poste sans encodage (clip préparé une fois sur le worker, puis en boucle).
# - --media-dir DOSSIER : médias de test déjà générés (loadtest-001.mp4…), réutilisés tels quels et jamais supprimés.
# - --folders N : N dossiers de test (LOADTEST et ses rubriques), médias répartis et décrits (métadonnées),
#   recherches par métadonnées.
# - Comptes « loadtest-* » et dossier « LOADTEST » créés dans le conteneur mam_api (remote_admin.py), purgés à la fin,
#   aussi après un échec ou Ctrl+C, puis vérification : médias, fichiers et comptes préexistants intacts.
# - FFmpeg du générateur (médias de test, émetteurs SRT) : image mam-media de la pile (libx264, SRT), conteneurs
#   éphémères étiquetés « mamload-gen », supprimés au nettoyage.
# - Relevés : docker stats des deux nœuds (worker par SSH, BatchMode), hôte du manager et du worker, PostgreSQL,
#   Prometheus, journaux des services.
# Arrêt automatique si la mémoire disponible d'un nœud passe sous LOADTEST_MIN_MEM_GB (2) ou l'espace libre sous la limite.
# Arrêt d'urgence : Ctrl+C ou `touch <dossier de travail>/STOP` (affiché au départ).
set -euo pipefail
cd "$(dirname "$0")/../.."
CONFIRM="" PROFILE=load USERS=50 WORKERS=0 FOLDERS=1 MEDIA=20 INGESTS=2 RAMP=120 STEADY=360 DOWN=60 BUDGET_GB=5 MIN_FREE_GB=20
SPIKE_BASE=50 SPIKE_PEAK=600 SPIKE_SECONDS=90 SPIKE_UPLOADS=10 BASE="http://127.0.0.1:8000" CACERT=""
OUT=${LOADTEST_OUT:-$PWD/loadtest-results-swarm}
while [ $# -gt 0 ]; do
  case "$1" in
    --confirm-swarm) CONFIRM=$2; shift ;; --profile) PROFILE=$2; shift ;;
    --users) USERS=$2; shift ;; --workers) WORKERS=$2; shift ;; --folders) FOLDERS=$2; shift ;; --media) MEDIA=$2; shift ;; --media-seconds) MEDIA_SECONDS=$2; shift ;; --long-media) LONG=$2; shift ;; --media-mix) MIX=$2; shift ;; --upload-span) UPSPAN=$2; shift ;; --ingests) INGESTS=$2; shift ;;
    --workflows) WFS=$2; shift ;; --wf-whisper) WF_WHISPER=$2; shift ;; --wf-drain) WF_DRAIN=$2; shift ;; --wf-subclips) WF_SUB=$2; shift ;; --wf-masters) WF_MASTERS=1 ;; --features) FEATURES=$2; shift ;; --feature-cases) FEATURE_CASES=$2; shift ;; --feature-show) FEATURE_SHOW=$2; shift ;; --streams) STREAMS=$2; shift ;; --media-dir) MEDIA_DIR=$2; shift ;; --wf-teletext) WF_TELETEXT=$2; shift ;; --wf-cases) WF_CASES=$2; shift ;;
    --ramp) RAMP=$2; shift ;; --think) THINK=$2; shift ;; --steady) STEADY=$2; shift ;; --down) DOWN=$2; shift ;;
    --spike-base) SPIKE_BASE=$2; shift ;; --spike-peak) SPIKE_PEAK=$2; shift ;;
    --spike-seconds) SPIKE_SECONDS=$2; shift ;; --spike-uploads) SPIKE_UPLOADS=$2; shift ;;
    --budget-gb) BUDGET_GB=$2; shift ;; --min-free-gb) MIN_FREE_GB=$2; shift ;; --out) OUT=$2; shift ;;
    --base) BASE=${2%/}; shift ;; --cacert) CACERT=$2; shift ;;
    *) echo "option inconnue : $1" >&2; exit 2 ;;
  esac
  shift
done
mkdir -p "$OUT"; : > "$OUT/run.log"
log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$OUT/run.log"; }
die() { log "REFUS : $*"; exit 3; }
[ "$CONFIRM" = mam ] || die "--confirm-swarm mam requis (cible en service : décision explicite)"
case "$PROFILE" in load|spike) ;; *) die "profil non pris en charge ici : $PROFILE (load, spike)" ;; esac
[ "$(docker info --format '{{.Swarm.ControlAvailable}}' 2>/dev/null)" = true ] || die "ce poste n'est pas un manager Swarm"
docker stack ls --format '{{.Name}}' | grep -qx mam || die "pile Swarm « mam » absente"

cid() { docker ps -q --filter "name=^mam_$1\." | head -1; }
API=$(cid api); PG=$(cid postgres); PROM=$(cid prometheus)
[ -n "$API" ] && [ -n "$PG" ] && [ -n "$PROM" ] || die "conteneurs api / postgres / prometheus introuvables sur ce nœud"
TAG=$(docker service inspect mam_indexer --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' | sed 's/@.*//')
GEN_IMAGE=$TAG
docker image inspect "$GEN_IMAGE" >/dev/null 2>&1 || die "image $GEN_IMAGE absente de ce nœud"
INGEST_NODE=$(docker node ls -q | while read -r n; do
  if [ "$(docker node inspect "$n" --format '{{index .Spec.Labels "mam.ingest"}}')" = true ]; then docker node inspect "$n" --format '{{.Status.Addr}}'; fi; done | head -1)
[ -n "$INGEST_NODE" ] || die "aucun nœud étiqueté mam.ingest"
SELF_ADDR=$(docker info --format '{{.Swarm.NodeAddr}}')
WORKER=""; [ "$INGEST_NODE" != "$SELF_ADDR" ] && WORKER=$(grep -hE '^MAM_WORKERS=' deploy/swarm/*.override.env 2>/dev/null | head -1 | cut -d= -f2 | tr -d '"' | cut -d' ' -f1)
W() { ssh -o BatchMode=yes -o ConnectTimeout=10 "$WORKER" "$@"; }
psql_q() { docker exec "$PG" sh -c "psql -U \"\${POSTGRES_USER:-mam}\" -d \"\${POSTGRES_DB:-\${POSTGRES_USER:-mam}}\" -AtF, -c \"$1\""; }
rpy() { { printf 'ARGS = %s\n' "$1"; cat scripts/loadtest/remote_admin.py; } | docker exec -i "$API" python - 2>>"$OUT/remote.err" | tail -n 1; }

WORK=$(mktemp -d "${LOADTEST_TMPDIR:-/var/tmp}/mamload-swarm.XXXXXX"); chmod 755 "$WORK"; mkdir -p "$WORK/media" "$WORK/bin"; chmod 777 "$WORK/media"
STOP="$WORK/STOP"
BASE_HOST=$(python3 -c "import sys, urllib.parse; print(urllib.parse.urlsplit(sys.argv[1]).hostname or '')" "$BASE")
CURL_TLS=(); [ -z "$CACERT" ] || CURL_TLS=(--cacert "$CACERT")
# FFmpeg du générateur : conteneur éphémère de l'image mam-media (le FFmpeg de ce poste n'a pas forcément libx264).
# Avec un worker, AUCUN encodage sur le manager : émetteurs SRT (sortie srt://) lancés sur le worker par SSH (arguments
# protégés par printf %q ; ssh -tt : l'arrêt du test arrête le conteneur distant), médias de test générés d'avance sur
# le worker (plus bas) ; loadtest.py réutilise les fichiers présents.
cat > "$WORK/bin/ffmpeg" <<EOF
#!/usr/bin/env bash
if [ -n "$WORKER" ] && [[ " \$* " == *" srt://"* ]]; then
  exec ssh -tt -o BatchMode=yes -o ConnectTimeout=10 "$WORKER" docker run --rm -i --init --network host --memory 768m \\
    --label mamload-gen=1 --entrypoint ffmpeg "$GEN_IMAGE" \$(printf '%q ' "\$@")
fi
exec docker run --rm -i --init --network host --memory 768m --label mamload-gen=1 --user "$(id -u):$(id -g)" \\
  -v "$WORK:$WORK" -v "$OUT:$OUT" --entrypoint ffmpeg "$GEN_IMAGE" "\$@"
EOF
chmod 755 "$WORK/bin/ffmpeg"
export PATH="$WORK/bin:$PATH"

# --- 1. Vérifications et état initial (lecture seule) ----------------------------------------------------------
curl -fs -m 5 "${CURL_TLS[@]}" "$BASE/health" >/dev/null || die "API $BASE injoignable"
if [ -n "$WORKER" ]; then W true || die "worker $WORKER injoignable par SSH (clé)"; fi
avail() { df -B1 --output=avail "$1" | tail -1 | tr -d ' '; }
FREE0=$(avail "$(docker info --format '{{.DockerRootDir}}')")
BUDGET=$((BUDGET_GB * 1024 ** 3)); MIN_FREE=$((MIN_FREE_GB * 1024 ** 3))
LIMIT=$(( FREE0 - BUDGET > MIN_FREE ? FREE0 - BUDGET : MIN_FREE ))
[ "$FREE0" -gt $((LIMIT + 1024 ** 3)) ] || die "espace libre du manager insuffisant ($((FREE0 / 1024 ** 3)) Go)"
WFREE0=""; WLIMIT=""
if [ -n "$WORKER" ]; then
  WFREE0=$(W "df -B1 --output=avail \$(docker info --format '{{.DockerRootDir}}') | tail -1" | tr -d ' ')
  WLIMIT=$(( WFREE0 - BUDGET > MIN_FREE ? WFREE0 - BUDGET : MIN_FREE ))
  [ "$WFREE0" -gt $((WLIMIT + 1024 ** 3)) ] || die "espace libre du worker insuffisant ($((WFREE0 / 1024 ** 3)) Go)"
fi
log "cible : pile Swarm mam ; API $BASE ; ingest SRT sur $INGEST_NODE ; générateur FFmpeg $GEN_IMAGE"
log "espace libre : manager $FREE0 (arrêt si < $LIMIT)${WORKER:+, worker $WFREE0 (arrêt si < $WLIMIT)}"
rpy '{"action": "snapshot"}' > "$OUT/baseline.json"
python3 - "$OUT/baseline.json" <<'EOF' || die "état initial illisible ou restes d'un test précédent (voir baseline.json)"
import json, sys
b = json.load(open(sys.argv[1]))
left = b["loadtest_leftovers"]
assert not any(left.values()), left
print(f"état initial : {b['assets']} médias, {b['s3_objects']} objets ({b['s3_bytes']} octets), {b['users']} comptes, {b['recordings']} enregistrements")
EOF
SINCE=$(python3 -c "import json; print(json.load(open('$OUT/baseline.json'))['server_now'])")
PORTS=""
if [ "$INGESTS" -gt 0 ]; then
  USED=$(psql_q "select listen_port from ingest_sources where listen_port is not null" | tr '\n' ' ')
  PORTS=$(python3 -c "used={int(x) for x in '$USED'.split()}; free=[p for p in range(9000, 9004) if p not in used]; print(','.join(map(str, free[:$INGESTS])))")
  [ "$(echo "$PORTS" | tr ',' '\n' | grep -c .)" -eq "$INGESTS" ] || die "pas assez de ports SRT libres (utilisés : $USED)"
  log "ports SRT de test : $PORTS (utilisés par des sources existantes : ${USED:-aucun})"
fi

if [ -n "${STREAMS:-}" ]; then
  USED=$(psql_q "select listen_port from ingest_sources where listen_port is not null" | tr '\n' ' ')
  STREAMS=$(python3 - "$STREAMS" "$USED $(echo "$PORTS" | tr ',' ' ')" <<'EOF'
import sys
used, out = {int(x) for x in sys.argv[2].split()}, []
for kind in sys.argv[1].split(","):
    port = next(p for p in (range(9000, 9004) if kind == "rendezvous" else range(1935, 1939)) if p not in used)
    used.add(port)
    out.append(f"{kind}:{port}")
print(",".join(out))
EOF
  ) || die "pas assez de ports libres pour --streams (utilisés : $USED $PORTS)"
  log "flux continus de plus : $STREAMS"
fi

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
  docker ps -q --filter label=mamload-gen=1 | xargs -r docker rm -f >/dev/null
  [ -n "$WORKER" ] && W 'docker ps -q --filter label=mamload-gen=1 | xargs -r docker rm -f >/dev/null; rm -rf /var/tmp/mamload-gen-media; true' 2>/dev/null
  [ -n "$WORKER" ] && W 'pkill -u "$(id -u)" -f "[m]amload-sampler"; true' 2>/dev/null
  for _ in $(seq 1 24); do
    n=$(psql_q "select count(*) from ingest_recordings where source_name like 'LOADTEST%' and status in ('receiving', 'finalizing')" 2>/dev/null | tr -d ' ')
    [ "${n:-0}" = 0 ] && break
    log "attente de $n réception(s) de test en cours de finalisation"
    sleep 5
  done
  local created='{}'
  [ -s "$OUT/created.json" ] && created=$(cat "$OUT/created.json")
  local folder; folder=$(python3 -c "import json; print(json.load(open('$OUT/preset.json'))['folder_id'])" 2>/dev/null || echo "")
  rpy "{\"action\": \"purge\", \"since\": \"$SINCE\", \"folder_id\": \"$folder\", \"created\": $created}" > "$OUT/purge.json"
  log "suppression : $(cat "$OUT/purge.json")"
  sleep 20
  rpy "{\"action\": \"verify\", \"created\": $created, \"baseline\": $(cat "$OUT/baseline.json")}" > "$OUT/verify.json"
  python3 - "$OUT/verify.json" <<'EOF' | tee -a "$OUT/run.log"
import json, sys
v = json.load(open(sys.argv[1]))
problems = [k for k in ("folder", "folders_left", "users", "groups", "sources", "recordings", "test_assets_left", "test_s3_keys_left", "preexisting_s3_missing", "sessions_left") if v.get(k)]
if not v.get("preexisting_assets_same"):
    problems.append("preexisting_assets_same")
print("vérification : " + ("aucun reste du test ; médias et fichiers préexistants intacts" if not problems else f"PROBLÈMES : {problems}"))
print(f"stockage objet : {v['s3_bytes_before']} → {v['s3_bytes']} octets ; nouveaux objets hors test : {len(v['s3_new_keys'])}")
EOF
  [ -f "$OUT/remote.err" ] && sed -i -E "s/$ADMIN_PW/***/g; s/$OP_PW/***/g" "$OUT/remote.err"
  rm -rf "$WORK"
  exit "$code"
}
trap cleanup EXIT
trap 'log "interruption"; exit 130' INT TERM
rpy "{\"action\": \"prepare\", \"ops\": 10, \"admin_pw\": \"$ADMIN_PW\", \"op_pw\": \"$OP_PW\"}" > "$OUT/preset.json"
python3 -c "import json; d=json.load(open('$OUT/preset.json')); assert d.get('folder_id'), d" || die "préparation refusée : $(cat "$OUT/preset.json") $(tail -3 "$OUT/remote.err")"
log "comptes de test et dossier LOADTEST créés ; arrêt d'urgence : Ctrl+C ou touch $STOP"

# --- 3. Relevés (lecture) ---------------------------------------------------------------------------------------
if [ "$PROFILE" = load ]; then DUR=$((RAMP + STEADY + DOWN)); else DUR=$((120 + SPIKE_SECONDS + 240)); fi
N=$(( (DUR + ${WF_DRAIN:-900} + 900) / 3 ))
STATS_LOOP=': mamload-sampler; for i in $(seq 1 '$N'); do t=$(date +%s); docker stats --no-stream --format "$t {{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.NetIO}},{{.BlockIO}}"; sleep 2; done'
( echo "t,name,cpu_pct,mem_bytes,mem_limit,net_rx,net_tx,blk_read,blk_write"
  while [ ! -e "$STOP" ]; do t=$(date +%s); docker stats --no-stream --format "$t {{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.NetIO}},{{.BlockIO}}"; sleep 2; done 2>/dev/null \
    | while read -r t rest; do echo "$rest" | python3 scripts/loadtest/parse_stats.py "$t"; done ) > "$OUT/containers.csv" &
PIDS+=($!)
if [ -n "$WORKER" ]; then
  ( echo "t,name,cpu_pct,mem_bytes,mem_limit,net_rx,net_tx,blk_read,blk_write"
    W "$STATS_LOOP" 2>/dev/null | while read -r t rest; do [ -e "$STOP" ] && break; echo "$rest" | python3 scripts/loadtest/parse_stats.py "$t"; done ) > "$OUT/containers-worker.csv" &
  PIDS+=($!)
fi
HOST_LOOP='dev=$(lsblk -no PKNAME $(findmnt -no SOURCE /) 2>/dev/null | head -1); dev=${dev:-sda}; root=$(docker info --format "{{.DockerRootDir}}"); : mamload-sampler; for i in $(seq 1 '$((N * 3 / 5))'); do read l1 _ < /proc/loadavg; m=$(awk "/MemAvailable/ {print \$2}" /proc/meminfo); a=$(df -B1 --output=avail $root | tail -1 | tr -d " "); d=$(awk -v d=$dev "\$3 == d {print \$6\",\"\$10\",\"\$13}" /proc/diskstats); echo "$(date +%s),$l1,$m,$a,$d"; sleep 5; done'
MIN_MEM_KB=$(awk -v g="${LOADTEST_MIN_MEM_GB:-2}" 'BEGIN {printf "%d", g * 1024 * 1024}')
watch_disk() {   # watch_disk LIMITE NOM : copie les lignes ; arrêt du test sous la limite d'espace libre ou de mémoire
  while IFS= read -r line; do
    [ -e "$STOP" ] && break
    echo "$line"
    m=$(echo "$line" | cut -d, -f3); a=$(echo "$line" | cut -d, -f4)
    if [ -n "$a" ] && [ "$a" -lt "$1" ] 2>/dev/null; then touch "$STOP"; echo "LIMITE DE STOCKAGE ATTEINTE ($2 : $a < $1)" >> "$OUT/run.log"; fi
    if [ -n "$m" ] && [ "$m" -lt "$MIN_MEM_KB" ] 2>/dev/null; then touch "$STOP"; echo "MÉMOIRE INSUFFISANTE ($2 : $m Kio disponibles < $MIN_MEM_KB)" >> "$OUT/run.log"; fi
  done
}
( echo "t,load1,mem_avail_kb,disk_avail,disk_read_sectors,disk_write_sectors,disk_io_ms"; bash -c "$HOST_LOOP" 2>/dev/null | watch_disk "$LIMIT" manager ) > "$OUT/host.csv" &
PIDS+=($!)
if [ -n "$WORKER" ]; then
  ( echo "t,load1,mem_avail_kb,disk_avail,disk_read_sectors,disk_write_sectors,disk_io_ms"; W "$HOST_LOOP" 2>/dev/null | watch_disk "$WLIMIT" worker ) > "$OUT/host-worker.csv" &
  PIDS+=($!)
fi
PGQ="SELECT extract(epoch FROM now())::bigint, (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()), (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND state = 'active'), (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'), xact_commit, xact_rollback, blks_read, blks_hit, tup_returned, tup_fetched, tup_inserted, tup_updated, coalesce((SELECT max(extract(epoch FROM now() - query_start) * 1000)::bigint FROM pg_stat_activity WHERE datname = current_database() AND state = 'active' AND pid <> pg_backend_pid()), 0) FROM pg_stat_database WHERE datname = current_database()"
( echo "t,connections,active,waiting_lock,xact_commit,xact_rollback,blks_read,blks_hit,tup_returned,tup_fetched,tup_inserted,tup_updated,longest_active_ms"
  while [ ! -e "$STOP" ]; do psql_q "$PGQ" 2>/dev/null; sleep 5; done ) > "$OUT/postgres.csv" &
PIDS+=($!)

# --- 4. Scénario ------------------------------------------------------------------------------------------------
# Médias de test générés sur le worker (jamais d'encodage sur le manager), mêmes paramètres que loadtest.make_media.
if [ -n "${MEDIA_DIR:-}" ]; then
  for i in $(seq -f %03g 1 "$MEDIA"); do ln "$MEDIA_DIR/loadtest-$i.mp4" "$WORK/media/" 2>/dev/null || cp "$MEDIA_DIR/loadtest-$i.mp4" "$WORK/media/" || die "média $MEDIA_DIR/loadtest-$i.mp4 absent"; done
  log "$MEDIA médias de test repris de $MEDIA_DIR"
fi
if [ -n "${STREAMS:-}" ]; then
  GENCLIP=(docker run --rm --network none --label mamload-gen=1 --entrypoint ffmpeg "$GEN_IMAGE" -nostdin -v error -f lavfi -i testsrc2=size=1280x720:rate=25 -f lavfi -i sine=frequency=1000
    -t 60 -c:v libx264 -preset veryfast -b:v 3M -maxrate 3M -bufsize 6M -g 50 -bf 0 -pix_fmt yuv420p -c:a aac -b:a 128k -ar 48000 -ac 2 -f mpegts -)
  if [ -n "$WORKER" ]; then W "$(printf '%q ' "${GENCLIP[@]}")"; else "${GENCLIP[@]}"; fi > "$WORK/emetteur.ts"
  cp scripts/loadtest/srt_rendezvous_send.py "$WORK/"
  [ -s "$WORK/emetteur.ts" ] || die "clip des émetteurs non généré"
fi
if [ -n "$WORKER" ] && [ "$MEDIA" -gt 0 ] && [ -z "${MEDIA_DIR:-}" ]; then
  LOOPS=$(( (${MEDIA_SECONDS:-30} + 29) / 30 - 1 )); RATE=$([ "$LOOPS" -gt 0 ] && echo 3000k || echo 4000k)   # long : 30 s répétées sans réencodage
  log "génération des $MEDIA médias de test sur le worker $WORKER (2 à la fois)"
  W "rm -rf /var/tmp/mamload-gen-media && mkdir -m 777 /var/tmp/mamload-gen-media && seq 1 $MEDIA | xargs -P 2 -I{} sh -c '
    n=\$(printf %03d {}); base=30; loops=$LOOPS; rate=$RATE; if [ {} -le ${LONG:-0} ]; then loops=59; rate=3000k; elif [ -n \"${MIX:-}\" ]; then set -- $(echo "${MIX:-}" | tr , ' '); shift \$(( ({} - 1) % \$# )); if [ \$1 -lt 30 ]; then base=\$1; loops=0; else loops=\$(( \$1 / 30 - 1 )); fi; fi; docker run --rm --network none --label mamload-gen=1 -v /var/tmp/mamload-gen-media:/m --entrypoint ffmpeg $GEN_IMAGE \
      -nostdin -v error -y -f lavfi -i testsrc2=size=1920x1080:rate=25:duration=\$base -f lavfi -i sine=frequency=\$((300 + 20 * {})):duration=\$base \
      -c:v libx264 -threads 2 -preset veryfast -b:v \$rate -pix_fmt yuv420p -c:a aac -b:a 192k -ar 48000 -ac 2 -shortest /m/loadtest-\$n.mp4
    [ \$loops -eq 0 ] || docker run --rm --network none --label mamload-gen=1 -v /var/tmp/mamload-gen-media:/m --entrypoint sh $GEN_IMAGE -c \
      \"ffmpeg -nostdin -v error -y -stream_loop \$loops -i /m/loadtest-\$n.mp4 -c copy /m/long-\$n.mp4 && mv /m/long-\$n.mp4 /m/loadtest-\$n.mp4\"'" \
    || die "génération des médias de test sur le worker impossible"
  scp -q -o BatchMode=yes "$WORKER:/var/tmp/mamload-gen-media/loadtest-*.mp4" "$WORK/media/" || die "copie des médias de test impossible"
  W "docker run --rm -v /var/tmp/mamload-gen-media:/m --entrypoint sh $GEN_IMAGE -c 'rm -f /m/*'; rm -rf /var/tmp/mamload-gen-media" || true
  log "$(ls "$WORK/media" | wc -l) médias de test copiés ($(du -sm "$WORK/media" | cut -f1) Mo)"
fi
T_START=$(date +%s)
SCEN=(--profile "$PROFILE" --users "$USERS" --workers "$WORKERS" --folders "$FOLDERS" --media "$MEDIA" --media-seconds "${MEDIA_SECONDS:-30}" --ingests "$INGESTS" --ramp "$RAMP" --steady "$STEADY" --down "$DOWN")
[ "$PROFILE" = spike ] && SCEN+=(--spike-base "$SPIKE_BASE" --spike-peak "$SPIKE_PEAK" --spike-seconds "$SPIKE_SECONDS" --spike-uploads "$SPIKE_UPLOADS")
[ -n "$PORTS" ] && SCEN+=(--ingest-ports "$PORTS")
SCEN+=(--long-media "${LONG:-0}" --upload-span "${UPSPAN:-0}")
[ -n "${MIX:-}" ] && SCEN+=(--media-mix "$MIX")
[ -n "${THINK:-}" ] && SCEN+=(--think "$THINK")   # temps de réflexion min,max (s) entre deux actions d'un utilisateur
[ "${WFS:-0}" -gt 0 ] && SCEN+=(--workflows "$WFS" --wf-whisper "${WF_WHISPER:-on}" --wf-drain "${WF_DRAIN:-900}" --wf-subclips "${WF_SUB:-0.33}" ${WF_MASTERS:+--wf-masters})
[ -n "${STREAMS:-}" ] && SCEN+=(--streams "$STREAMS" --stream-peer "$SELF_ADDR")
[ "${FEATURES:-0}" -gt 0 ] && SCEN+=(--features "$FEATURES")
[ -z "${FEATURE_CASES:-}" ] || SCEN+=(--feature-cases "$FEATURE_CASES")
[ -z "${FEATURE_SHOW:-}" ] || SCEN+=(--feature-show "$FEATURE_SHOW")
SFTP_PW=""
if [ -n "${WF_MASTERS:-}" ]; then
  SFTP_PW=$(python3 -c "import secrets; print(secrets.token_hex(16))")
  if SFTP_USERS="theia:$SFTP_PW:::depot" docker run -d --rm --label mamload-gen=1 --name mamload-sftp -e SFTP_USERS -p "$SELF_ADDR:2222:22" atmoz/sftp:latest >/dev/null; then
    SCEN+=(--wf-sftp "$SELF_ADDR:2222")
  else log "ATTENTION serveur SFTP de test non démarré : livraison et watch folder distant écartés"; fi
  [ -z "${WF_CASES:-}" ] || SCEN+=(--wf-cases "$WF_CASES")
  [ -z "${WF_TELETEXT:-}" ] || SCEN+=(--wf-teletext "$WF_TELETEXT")
fi
log "scénario : ${SCEN[*]} (durée prévue $DUR s)"
LOADTEST_GEN_IMAGE="$GEN_IMAGE" LOADTEST_SFTP_PW="$SFTP_PW" LOADTEST_ADMIN_PW="$ADMIN_PW" LOADTEST_OP_PW="$OP_PW" LOADTEST_STOP="$STOP" LOADTEST_WORK="$WORK" \
  python3 scripts/loadtest/loadtest.py --base "$BASE" --allow-host "$BASE_HOST" ${CACERT:+--cacert "$CACERT"} --srt-host "$INGEST_NODE" \
  --preset "$OUT/preset.json" --out "$OUT" "${SCEN[@]}" 2>&1 | tee -a "$OUT/run.log"
T_END=$(date +%s)
[ -z "$SFTP_PW" ] || docker exec mamload-sftp sh -c "cd /home/theia/depot && find . -type f | sort | xargs -r -d '\n' ls -l" > "$OUT/sftp.txt" 2>/dev/null || true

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
  docker exec "$PROM" wget -qO- "http://localhost:9090/api/v1/query?query=$enc&time=$T_END" > "$OUT/prom_$name.json" 2>/dev/null || true
done
# Délai par service : « docker service logs » peut se figer (tâches disparues après un redéploiement).
for s in api ingest transcoder indexer ffmpeg-launcher search-sync; do timeout 60 docker service logs --raw --since "${RANGE}s" "mam_$s" 2>/dev/null; done \
  | grep -iE '"level": ?"(warning|error|critical)"' | sed -E 's/(passphrase|password|token|secret)([^,]*)/\1=***/gI' | tail -n 400 > "$OUT/warnings.log" || true
log "scénario terminé ($RANGE s) ; résultats dans $OUT"
