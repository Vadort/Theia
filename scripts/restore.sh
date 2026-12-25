#!/usr/bin/env bash
# Restauration de la base PostgreSQL de Theia (Docker Swarm ou Compose), à lancer sur le serveur de la base principale.
#   scripts/restore.sh --list            sauvegardes présentes sur ce serveur (interface et scripts/backup.sh)
#   scripts/restore.sh --test FICHIER    essai dans une base jetable, isolée : la base de Theia n'est pas touchée
#   scripts/restore.sh FICHIER [--yes]   restaure ; la base actuelle est gardée à côté
#
# La sauvegarde est d'abord relue en entier, puis restaurée dans une base NEUVE pendant que Theia continue de tourner. Ce
# n'est qu'une fois complète qu'elle prend la place de l'actuelle, par un simple changement de nom (quelques secondes). Un
# fichier abîmé, un disque plein ou une coupure en route laisse donc la base actuelle intacte.
# La réplique PostgreSQL suit d'elle-même. Médias : non concernés.
#
# Variables : COMPOSE_PROJECT (pile/projet, défaut mam), BACKUP_DIR (~/mam-backups), DB_BACKUP_HOST_ROOT (/srv/DB_PGSQL).
set -euo pipefail
FILE="" MODE=restore YES=0
for a in "$@"; do
  case "$a" in
    --list) MODE=list ;; --test) MODE=test ;; --yes) YES=1 ;;
    -*) echo "option inconnue : $a" >&2; exit 2 ;;
    *) FILE=$(realpath -m -- "$a") ;;             # avant le changement de dossier
  esac
done
cd "$(dirname "$0")/.."
PROJECT=${COMPOSE_PROJECT:-mam}
LOCAL_DIR=${DB_BACKUP_HOST_ROOT:-/srv/DB_PGSQL}/BACKUP
IMAGE=$(sed -n 's/^ *image: *\(postgres:[^ ]*\).*/\1/p' docker-compose.yml | head -n1)
log() { printf '%s restore %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERREUR $*" >&2; exit 1; }

if [ "$MODE" = list ]; then
  # Dossier de l'interface réservé à l'utilisateur des conteneurs : lu par un conteneur, en lecture seule.
  if docker run --rm --user 0 --network none -v /:/host:ro --entrypoint test "$IMAGE" -d "/host$LOCAL_DIR"; then
    echo "$LOCAL_DIR :"
    docker run --rm --user 0 --network none -v "$LOCAL_DIR:/b:ro" --entrypoint sh "$IMAGE" -c 'cd /b && ls -lht *.dump 2>/dev/null || echo "  aucune"'
  fi
  echo "${BACKUP_DIR:-$HOME/mam-backups} :"
  (cd "${BACKUP_DIR:-$HOME/mam-backups}" 2>/dev/null && ls -lht -- *.dump 2>/dev/null) || echo "  aucune"
  exit 0
fi

[ -n "$FILE" ] || { sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 2; }
if [ -r "$FILE" ]; then read_file() { cat -- "$FILE"; }
else
  docker run --rm --user 0 --network none -v "$(dirname "$FILE"):/b:ro" --entrypoint test "$IMAGE" -f "/b/$(basename "$FILE")" 2>/dev/null \
    || die "fichier introuvable : $FILE (scripts/restore.sh --list)"
  read_file() { docker run --rm --user 0 --network none -v "$(dirname "$FILE"):/b:ro" --entrypoint cat "$IMAGE" "/b/$(basename "$FILE")"; }
fi

SCRATCH=""
cleanup() { [ -z "$SCRATCH" ] || docker rm -f -v "$SCRATCH" >/dev/null 2>&1 || true; }
trap cleanup EXIT
if [ "$MODE" = test ]; then
  SCRATCH="theia-restore-test-$$"
  docker run -d --name "$SCRATCH" --network none -e POSTGRES_USER=mam -e POSTGRES_DB=mam -e POSTGRES_HOST_AUTH_METHOD=trust "$IMAGE" >/dev/null
  PG=$SCRATCH
  for _ in $(seq 120); do docker exec "$PG" pg_isready -q -h 127.0.0.1 -U mam && break; sleep 0.5; done   # TCP : après la création de la base
else
  PG=$(docker ps -q --filter "label=com.docker.swarm.service.name=${PROJECT}_postgres" | head -n1)
  SWARM=${PG:+1}
  [ -n "$PG" ] || PG=$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.service=postgres | head -n1)
  [ -n "$PG" ] || die "PostgreSQL ne tourne pas sur ce serveur"
fi
pg() { docker exec -i "$PG" "$@"; }
DB_USER=$(pg printenv POSTGRES_USER || echo mam); DB=$(pg printenv POSTGRES_DB || echo mam)
sql() { pg psql -U "$DB_USER" -d "$1" -XAtq -v ON_ERROR_STOP=1 -c "$2" </dev/null; }
[ "$(sql "$DB" 'select pg_is_in_recovery()')" = f ] \
  || die "cette base est la réplique : scripts/swarm.sh db-switchover d'abord (ou lancer la commande sur l'autre serveur)"

log "lecture complète de $(basename "$FILE")"
read_file | pg pg_restore -f /dev/null || die "sauvegarde abîmée ou illisible : rien n'a été modifié"

STAMP=$(date -u +%Y%m%d%H%M%S)
NEW="${DB}_restauration_$STAMP" OLD="${DB}_avant_$STAMP"
sql postgres "create database \"$NEW\" owner \"$DB_USER\" template template0"
drop_new() {   # sortie en échec : base actuelle rouverte, copie inachevée supprimée
  [ "$MODE" = test ] || sql postgres "alter database \"$DB\" allow_connections true" >/dev/null 2>&1 || true
  sql postgres "drop database if exists \"$NEW\" with (force)" >/dev/null 2>&1 || true
  cleanup
}
trap drop_new EXIT
START=$(date +%s)
read_file | pg pg_restore -U "$DB_USER" -d "$NEW" --no-owner --exit-on-error --single-transaction || die "restauration en échec : la base actuelle n'a pas été modifiée"
TABLES=$(sql "$NEW" "select count(*) from information_schema.tables where table_schema = 'public'")
[ "$(sql "$NEW" "select to_regclass('public.assets') is not null and to_regclass('public.alembic_version') is not null")" = t ] \
  || die "ce fichier n'est pas une sauvegarde de Theia : rien n'a été modifié"
# Jobs « en cours » à la date de la sauvegarde : annulés (repris, ils referaient des envois ou des suppressions). Sessions
# fermées. Mêmes instructions que mam/dbrestore.py ; une table absente d'une vieille version est ignorée.
for s in \
  "delete from sessions" \
  "update workflow_media_jobs set status = 'cancelled', error = 'annulé : base restaurée depuis une sauvegarde', finished_at = now() where status in ('pending', 'processing')" \
  "update workflow_steps set status = 'cancelled', error = 'annulé : base restaurée depuis une sauvegarde', finished_at = now() where status not in ('succeeded', 'failed', 'cancelled')" \
  "update workflow_runs set status = 'cancelled', error = 'annulé : base restaurée depuis une sauvegarde', finished_at = now() where status in ('pending', 'running')" \
  "update send_jobs set status = 'failed', error = 'annulé : base restaurée depuis une sauvegarde', finished_at = now() where status in ('pending', 'processing')"; do
  sql "$NEW" "$s" >/dev/null 2>&1 || log "non appliqué (table absente de cette version ?) : ${s:0:60}"
done
sql "$NEW" analyze
VERSION=$(sql "$NEW" 'select version_num from alembic_version')
log "OK $TABLES tables, $(sql "$NEW" 'select count(*) from assets') médias, version de la base $VERSION ($(( $(date +%s) - START )) s)"
if [ "$MODE" = test ]; then log "OK essai réussi : cette sauvegarde est restaurable. La base de Theia n'a pas été touchée"; exit 0; fi

CURRENT=$(sql "$DB" 'select version_num from alembic_version' 2>/dev/null || echo inconnue)
log "base actuelle : $(sql "$DB" 'select count(*) from assets' 2>/dev/null || echo '?') médias, version $CURRENT"
if [ "$YES" != 1 ]; then
  [ -t 0 ] || die "sans terminal : ajouter --yes"
  read -r -p "Remplacer la base actuelle ? Tout ce qui a été fait dans Theia depuis cette sauvegarde n'y sera plus. [o/N] " r
  [[ "$r" =~ ^[oOyY] ]] || { log "annulé : rien n'a été modifié"; exit 0; }
fi
# Une seule transaction : les deux changements de nom, ou aucun. Connexions refusées puis coupées juste avant.
swap() {   # swap ACTUELLE GARDÉE_SOUS NOUVELLE
  sql postgres "alter database \"$1\" allow_connections false" || return 1
  local i
  for i in 1 2 3 4 5; do
    sql postgres "select pg_terminate_backend(pid, 5000) from pg_stat_activity where datname in ('$1', '$3')" >/dev/null || true
    if sql postgres "begin; alter database \"$1\" rename to \"$2\"; alter database \"$3\" rename to \"$1\"; commit" 2>/dev/null; then
      sql postgres "alter database \"$2\" allow_connections true"; return 0; fi
    sleep 1
  done
  sql postgres "alter database \"$1\" allow_connections true"; return 1
}
# Droits en cache (Valkey), numérotés : un numéro déjà servi ferait appliquer ceux de l'autre base.
RIGHTS=$(sql "$DB" 'select max(version) from rights_version' 2>/dev/null || true)
sql "$NEW" "update rights_version set version = greatest(version, ${RIGHTS:-0}) + 1" >/dev/null 2>&1 || true
swap "$DB" "$OLD" "$NEW" || die "changement de base impossible : la base actuelle est toujours en service"
trap cleanup EXIT
log "OK base restaurée ; l'ancienne est gardée sous le nom $OLD"

# Services relancés : aucun ne continue un travail commencé avec l'ancienne base.
APP="api indexer transcoder transcoder-extra workflow search-sync ingest db-backup guardian mos-gateway"
if [ "$VERSION" != "$CURRENT" ]; then
  log "À FAIRE la sauvegarde vient d'une autre version de Theia : $([ -n "$SWARM" ] && echo "scripts/swarm.sh deploy prod" || echo "docker compose up -d") la met à niveau"
elif [ -n "$SWARM" ]; then
  for s in $APP; do
    ! docker service inspect "${PROJECT}_$s" >/dev/null 2>&1 || docker service update --force --detach "${PROJECT}_$s" >/dev/null || log "ERREUR service $s à relancer"
  done
  log "services relancés"
else
  docker compose restart $(docker compose ps --services | grep -xE "${APP// /|}") && log "services relancés"
fi
log "À FAIRE index de recherche : $([ -n "$SWARM" ] && echo 'scripts/swarm.sh reindex' || echo 'docker compose exec api python -m mam.cli reindex')"
log "Une fois tout vérifié, supprimer l'ancienne base : docker exec $(docker ps --filter id="$PG" --format '{{.Names}}') dropdb -U $DB_USER --force $OLD"
