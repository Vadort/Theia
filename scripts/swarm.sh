#!/usr/bin/env bash
# Exploitation de Theia sur Docker Swarm (pile « mam »). Procédure complète : docs/deployment.md.
#
#   scripts/swarm.sh label NŒUD [data] [media]     étiquettes de placement (mam.data / mam.media)
#   scripts/swarm.sh build [TAG]                   images runtime / media / mounter (+ push si MAM_REGISTRY)
#   scripts/swarm.sh secrets [--from-env FICHIER]  secrets Swarm manquants (aléatoires, ou repris d'un .env Compose)
#   scripts/swarm.sh tls CERT.pem CLE.pem          certificat HTTPS de production (secrets mam_tls_cert / mam_tls_key)
#   scripts/swarm.sh deploy local|prod [--no-logs] [--no-monitoring]
#   scripts/swarm.sh mounter                       storage-mounter (Compose) sur le nœud média
#   scripts/swarm.sh migrate | setup               jobs ponctuels (migrations, comptes ES/PG + Kibana)
#   scripts/swarm.sh reindex [--repair]            index de recherche : reconstruction, ou réparation (cron nocturne)
#   scripts/swarm.sh status | verify [URL]         état des services ; contrôles (santé, réplicas, conteneurs FFmpeg)
#   scripts/swarm.sh backup [--with-media]         = scripts/backup.sh (à lancer sur le nœud data)
#   scripts/swarm.sh rm                            retire la pile (volumes et secrets conservés)
#
# Variables de déploiement : deploy/swarm/local.env ou deploy/swarm/production.env (non secrètes) ;
# réglages de l'application : deploy/swarm/mam.env ; TAG des images : MAM_TAG (défaut : commit git court).
# Aucun secret n'est affiché ni passé en argument de commande (entrée standard de `docker secret create`).
set -euo pipefail
cd "$(dirname "$0")/.."

STACK=mam
SWARM_DIR=deploy/swarm
NODE_SECRETS=${MAM_NODE_SECRETS:-/etc/mam/secrets}
log() { printf '%s swarm %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERREUR $*" >&2; exit 1; }

# Secrets : nom Swarm → variable d'un .env Compose (reprise lors d'une migration depuis Compose)
SECRETS=(postgres_password:POSTGRES_PASSWORD database_url:DATABASE_URL s3_access_key:S3_ACCESS_KEY
         s3_secret_key:S3_SECRET_KEY es_password:ES_PASSWORD launcher_token:LAUNCHER_TOKEN mounter_token:MOUNTER_TOKEN
         kibana_system_password:KIBANA_SYSTEM_PASSWORD kibana_encryption_key:KIBANA_ENCRYPTION_KEY
         filebeat_password:FILEBEAT_PASSWORD kibana_user_password:KIBANA_USER_PASSWORD
         grafana_admin_password:GRAFANA_ADMIN_PASSWORD grafana_es_password:GRAFANA_ES_PASSWORD
         es_monitor_password:ES_MONITOR_PASSWORD pg_monitor_password:PG_MONITOR_PASSWORD)
NODE_FILE_SECRETS=(database_url mounter_token)   # aussi écrits en fichiers 0600 pour storage-mounter (Compose)

load_env() {   # $1 : local | prod
  local file
  case "${1:-}" in
    local) file=$SWARM_DIR/local.env ;;
    prod) file=$SWARM_DIR/production.env ;;
    *) die "environnement attendu : local ou prod" ;;
  esac
  [ -f "$file" ] || die "$file absent (copier $file.example)"
  [ -f "$SWARM_DIR/mam.env" ] || die "$SWARM_DIR/mam.env absent (copier mam.env.example)"
  set -a; . "$file"; set +a
  images
}

images() {
  MAM_TAG=${MAM_TAG:-$(git rev-parse --short HEAD 2>/dev/null || echo latest)}
  export MAM_TAG
  export MAM_IMAGE_RUNTIME=${MAM_IMAGE_RUNTIME:-${MAM_REGISTRY:-}mam-runtime:$MAM_TAG}
  export MAM_IMAGE_MEDIA=${MAM_IMAGE_MEDIA:-${MAM_REGISTRY:-}mam-media:$MAM_TAG}
  export MAM_IMAGE_MOUNTER=${MAM_IMAGE_MOUNTER:-${MAM_REGISTRY:-}mam-mounter:$MAM_TAG}
}

config_version() {   # empreinte des fichiers montés en configs Swarm (immuables : nouveau nom à chaque changement)
  local extra=()
  for f in "${MAM_RULES_THRESHOLDS:-}" "${MAM_ALERTMANAGER_CONFIG:-}"; do if [ -n "$f" ]; then extra+=("$f"); fi; done
  {
    find deploy/logs/filebeat.yml deploy/monitoring "$SWARM_DIR/traefik-dynamic.yml" deploy/logs/kibana-objects.ndjson \
         -type f \( -name '*.yml' -o -name '*.json' -o -name '*.ndjson' \) -print0 | sort -z | xargs -0 cat
    [ ${#extra[@]} -eq 0 ] || cat "${extra[@]}"
  } | sha256sum | cut -c1-10
}

secret_exists() { docker secret inspect "${STACK}_$1" >/dev/null 2>&1; }

cmd_label() {
  local node=${1:?nœud}; shift
  [ $# -gt 0 ] || die "rôle attendu : data et/ou media"
  for role in "$@"; do
    case "$role" in data|media) docker node update --label-add "mam.$role=true" "$node" >/dev/null ;;
                    *) die "rôle inconnu : $role" ;; esac
    log "OK $node : mam.$role=true"
  done
}

cmd_build() {
  MAM_TAG=${1:-${MAM_TAG:-}}; images
  docker build --target runtime -t "$MAM_IMAGE_RUNTIME" .
  docker build --target media -t "$MAM_IMAGE_MEDIA" .
  docker build --target mounter -t "$MAM_IMAGE_MOUNTER" .
  if [ -n "${MAM_REGISTRY:-}" ]; then
    for i in "$MAM_IMAGE_RUNTIME" "$MAM_IMAGE_MEDIA" "$MAM_IMAGE_MOUNTER"; do docker push "$i"; done
  else
    log "pas de MAM_REGISTRY : images locales (un seul nœud, ou les charger sur chaque nœud qui les exécute)"
  fi
  log "OK images $MAM_IMAGE_RUNTIME $MAM_IMAGE_MEDIA $MAM_IMAGE_MOUNTER"
}

cmd_secrets() {
  local from=""
  [ "${1:-}" = "--from-env" ] && from=${2:?fichier .env}
  umask 077
  local node_dir_ok=0
  if mkdir -p "$NODE_SECRETS" 2>/dev/null && [ -w "$NODE_SECRETS" ]; then node_dir_ok=1; chmod 700 "$NODE_SECRETS"; fi
  declare -A values=()
  for pair in "${SECRETS[@]}"; do
    local name=${pair%%:*} var=${pair#*:} value=""
    if secret_exists "$name"; then log "existe : ${STACK}_$name"; continue; fi
    if [ -n "$from" ]; then
      value=$(grep -E "^${var}=" "$from" | tail -n1 | cut -d= -f2- || true)
      [ -n "$value" ] || die "$var absent de $from"
    elif [ "$name" = database_url ]; then
      [ -n "${values[postgres_password]:-}" ] || die "mam_database_url manquant alors que mam_postgres_password existe : le recréer avec --from-env"
      value="postgresql+psycopg://mam:${values[postgres_password]}@postgres:5432/mam"
    elif [ "$name" = s3_access_key ]; then
      value="mam-$(openssl rand -hex 6)"
    elif [ "$name" = kibana_encryption_key ]; then
      value=$(openssl rand -hex 32)
    else
      value=$(openssl rand -hex 24)
    fi
    values[$name]=$value
    printf '%s' "$value" | docker secret create --label mam=true "${STACK}_$name" - >/dev/null
    log "créé : ${STACK}_$name"
    if [[ " ${NODE_FILE_SECRETS[*]} " == *" $name "* ]]; then
      if [ "$node_dir_ok" = 1 ]; then printf '%s' "$value" >"$NODE_SECRETS/$name"; chmod 600 "$NODE_SECRETS/$name"
      else log "ATTENTION $NODE_SECRETS non inscriptible : créer $NODE_SECRETS/$name (0600) sur le nœud média pour storage-mounter"; fi
    fi
  done
  log "terminé (valeurs jamais affichées ; un secret Swarm ne se relit pas : conserver la source de --from-env en lieu sûr)"
}

cmd_tls() {
  local cert=${1:?certificat PEM (chaîne complète)} key=${2:?clé privée PEM}
  openssl x509 -in "$cert" -noout -subject -enddate >&2 || die "certificat illisible : $cert"
  openssl pkey -in "$key" -noout 2>/dev/null || die "clé illisible : $key"
  [ "$(openssl x509 -in "$cert" -noout -pubkey | sha256sum)" = "$(openssl pkey -in "$key" -pubout | sha256sum)" ] \
    || die "la clé ne correspond pas au certificat"
  local suffix=${3:-}
  docker secret create --label mam=true "mam_tls_cert$suffix" "$cert" >/dev/null
  docker secret create --label mam=true "mam_tls_key$suffix" "$key" >/dev/null
  log "OK secrets mam_tls_cert$suffix / mam_tls_key$suffix (renouvellement : suffixe, puis MAM_SECRET_TLS_CERT/KEY et deploy)"
}

stack_files() {   # $1 : local | prod ; puis options
  local env=$1; shift
  local files=(-c "$SWARM_DIR/stack.yml")
  local logs=1 mon=1
  for o in "$@"; do case "$o" in --no-logs) logs=0 ;; --no-monitoring) mon=0 ;; *) die "option inconnue : $o" ;; esac; done
  [ $logs = 1 ] && files+=(-c "$SWARM_DIR/stack.logs.yml")
  [ $mon = 1 ] && files+=(-c "$SWARM_DIR/stack.monitoring.yml")
  files+=(-c "$SWARM_DIR/stack.$env.yml")
  [ $logs = 1 ] && [ $mon = 1 ] && files+=(-c "$SWARM_DIR/stack.$env.observability.yml")
  printf '%s\n' "${files[@]}"
}

cmd_deploy() {
  local env=${1:?local ou prod}; shift
  load_env "$env"
  MAM_CONFIG_VERSION=$(config_version); export MAM_CONFIG_VERSION
  mapfile -t files < <(stack_files "$env" "$@")
  [ -d "$MAM_STORAGE_ROOT" ] || log "ATTENTION $MAM_STORAGE_ROOT absent sur ce nœud : le créer sur le nœud média (mkdir -p, propagation)"
  log "déploiement $env (images $MAM_TAG, configs $MAM_CONFIG_VERSION)"
  docker stack deploy --with-registry-auth --prune --detach=false "${files[@]}" "$STACK"
  log "OK pile déployée : scripts/swarm.sh status"
}

cmd_render() {   # rendu complet de la pile (contrôle hors déploiement)
  local env=${1:?local ou prod}; shift
  load_env "$env"
  MAM_CONFIG_VERSION=$(config_version); export MAM_CONFIG_VERSION
  mapfile -t files < <(stack_files "$env" "$@")
  docker stack config "${files[@]}"
}

run_job() {   # $1 : nom ; $2.. : options de docker service create puis image et commande
  local name="${STACK}_$1"; shift
  docker service rm "$name" >/dev/null 2>&1 || true
  docker service create --detach --mode replicated-job --restart-condition none --name "$name" \
    --network mam-backend --label mam=job "$@" >/dev/null
  local state=""
  for _ in $(seq 600); do
    state=$(docker service ps "$name" --format '{{.CurrentState}}' --no-trunc | head -n1)
    case "$state" in Complete*|Failed*|Rejected*) break ;; esac
    sleep 2
  done
  docker service logs --raw "$name" 2>/dev/null | tail -n 30
  docker service rm "$name" >/dev/null
  case "$state" in Complete*) log "OK job $name" ;; *) die "job $name : $state" ;; esac
}

app_secret_args() {
  local args=()
  for s in "$@"; do args+=(--secret "source=${STACK}_$s,target=$s"); done
  printf '%s\n' "${args[@]}"
}

cmd_migrate() {
  images
  mapfile -t sec < <(app_secret_args database_url)
  run_job migrate "${sec[@]}" -e DATABASE_URL_FILE=/run/secrets/database_url \
    --constraint node.labels.mam.media==true "$MAM_IMAGE_RUNTIME" alembic upgrade head
}

cmd_setup() {
  images
  local ver; ver=$(config_version)
  docker config inspect "mam_kibana_objects_$ver" >/dev/null 2>&1 \
    || docker config create "mam_kibana_objects_$ver" deploy/logs/kibana-objects.ndjson >/dev/null
  mapfile -t sec < <(app_secret_args database_url es_password kibana_system_password filebeat_password \
    kibana_user_password grafana_es_password es_monitor_password pg_monitor_password)
  run_job setup "${sec[@]}" --config "source=mam_kibana_objects_$ver,target=/etc/mam/kibana-objects.ndjson" \
    -e DATABASE_URL_FILE=/run/secrets/database_url -e ES_PASSWORD_FILE=/run/secrets/es_password \
    -e KIBANA_SYSTEM_PASSWORD_FILE=/run/secrets/kibana_system_password -e FILEBEAT_PASSWORD_FILE=/run/secrets/filebeat_password \
    -e KIBANA_USER_PASSWORD_FILE=/run/secrets/kibana_user_password -e GRAFANA_ES_PASSWORD_FILE=/run/secrets/grafana_es_password \
    -e ES_MONITOR_PASSWORD_FILE=/run/secrets/es_monitor_password -e PG_MONITOR_PASSWORD_FILE=/run/secrets/pg_monitor_password \
    -e ES_URL=http://elasticsearch:9200 -e KIBANA_URL=http://kibana:5601 -e KIBANA_OBJECTS=/etc/mam/kibana-objects.ndjson \
    -e LOGS_RETENTION_DAYS="${LOGS_RETENTION_DAYS:-7}" "$MAM_IMAGE_RUNTIME" python -m mam.observability_setup
}

cmd_reindex() {
  # Options transmises à « python -m mam.cli reindex » : --repair (réparation en place, planifiable chaque nuit),
  # --keep-old, --batch-size N ; sans option : reconstruction complète sans interruption.
  local arg
  for arg in "$@"; do
    case "$arg" in --repair|--keep-old|--batch-size|[0-9]*) ;; *) die "option de reindex inconnue : $arg" ;; esac
  done
  images
  mapfile -t sec < <(app_secret_args database_url es_password)
  run_job reindex "${sec[@]}" -e DATABASE_URL_FILE=/run/secrets/database_url -e ES_PASSWORD_FILE=/run/secrets/es_password \
    --env-file "$SWARM_DIR/mam.env" "$MAM_IMAGE_RUNTIME" python -m mam.cli reindex "$@"
}

cmd_mounter() {
  images
  [ -r "$NODE_SECRETS/database_url" ] && [ -r "$NODE_SECRETS/mounter_token" ] \
    || die "$NODE_SECRETS/database_url et mounter_token requis (scripts/swarm.sh secrets sur ce nœud, ou copie 0600)"
  docker compose -f "$SWARM_DIR/node/storage-mounter.yml" up -d
}

cmd_status() {
  docker stack services "$STACK" --format 'table {{.Name}}\t{{.Mode}}\t{{.Replicas}}\t{{.Image}}'
  local bad
  bad=$(docker stack ps "$STACK" --filter desired-state=running --format '{{.Name}} {{.CurrentState}} {{.Error}}' | grep -v ' Running' || true)
  [ -z "$bad" ] || { echo; echo "Tâches non démarrées :"; echo "$bad"; }
}

cmd_verify() {
  local url=${1:-http://127.0.0.1:${MAM_HTTP_PORT:-8000}} ok=1
  while read -r name replicas; do
    local cur=${replicas%%/*} want=${replicas#*/}; want=${want%% *}
    if [ "$cur" != "$want" ]; then log "KO $name $replicas"; ok=0; else log "OK $name $replicas"; fi
  done < <(docker stack services "$STACK" --format '{{.Name}} {{.Replicas}}')
  if curl -fsS -m 10 "$url/ready" >/dev/null; then log "OK $url/ready"; else log "KO $url/ready"; ok=0; fi
  local jobs; jobs=$(docker ps -q --filter label=mam.ffmpeg-job | wc -l)
  [ "$jobs" -le 8 ] && log "OK conteneurs FFmpeg actifs sur ce nœud : $jobs (8 au plus)" || { log "KO $jobs conteneurs FFmpeg"; ok=0; }
  [ $ok = 1 ] || die "vérification en échec"
}

case "${1:-}" in
  label) shift; cmd_label "$@" ;;
  build) shift; cmd_build "$@" ;;
  secrets) shift; cmd_secrets "$@" ;;
  tls) shift; cmd_tls "$@" ;;
  deploy) shift; cmd_deploy "$@" ;;
  render) shift; cmd_render "$@" ;;
  migrate) cmd_migrate ;;
  setup) cmd_setup ;;
  reindex) shift; cmd_reindex "$@" ;;
  mounter) cmd_mounter ;;
  status) cmd_status ;;
  verify) shift; cmd_verify "$@" ;;
  backup) shift; exec scripts/backup.sh "$@" ;;
  rm) docker stack rm "$STACK"; docker compose -f "$SWARM_DIR/node/storage-mounter.yml" down 2>/dev/null || true ;;
  *) sed -n '2,18p' "$0"; exit 2 ;;
esac
