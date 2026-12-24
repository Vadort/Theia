#!/usr/bin/env bash
# Sauvegarde de Theia (Docker Swarm ou Compose) : PostgreSQL (source de vérité) et, en option, les médias MinIO.
# Swarm : à lancer sur le nœud « data » (conteneur mam_postgres local) ; sinon pile Compose du dossier.
#   scripts/backup.sh                 dump PostgreSQL vérifié, rotation
#   scripts/backup.sh --with-media    + archive du volume MinIO (originaux et dérivés)
# Elasticsearch n'est pas sauvegardé : l'index se reconstruit depuis PostgreSQL (mam.cli reindex).
# Redis n'est pas sauvegardé : files de tâches, rattrapées par le reconcile depuis PostgreSQL.
#
# Variables : BACKUP_DIR (défaut ~/mam-backups), BACKUP_RETENTION_DAYS (dumps, défaut 7),
#             BACKUP_MEDIA_KEEP (archives médias conservées, défaut 2), COMPOSE_PROJECT (pile/projet, défaut mam).
# Médias MinIO : dossier MINIO_DATA_DIR s'il est réglé (.env, ou deploy/swarm/*.override.env : disque séparé choisi par
# scripts/install.sh), sinon volume <projet>_miniodata, dans les deux modes (nœud « data » en Swarm).
# ⚠ Une sauvegarde sur le même disque ne protège pas d'une panne du serveur : copier BACKUP_DIR ailleurs.
# Ne lit aucun secret : pg_dump s'exécute dans le conteneur avec ses propres variables.
set -euo pipefail
cd "$(dirname "$0")/.."

WITH_MEDIA=0
[ "${1:-}" = "--with-media" ] && WITH_MEDIA=1
DIR=${BACKUP_DIR:-$HOME/mam-backups}
RETENTION_DAYS=${BACKUP_RETENTION_DAYS:-7}
MEDIA_KEEP=${BACKUP_MEDIA_KEEP:-2}
PROJECT=${COMPOSE_PROJECT:-mam}
TS=$(date -u +%Y%m%dT%H%M%SZ)
log() { printf '%s backup %s\n' "$(date -u +%FT%TZ)" "$*"; }

umask 077
mkdir -p "$DIR"
exec 9>"$DIR/.lock"
flock -n 9 || { log "ERREUR sauvegarde déjà en cours"; exit 1; }

# --- PostgreSQL ---------------------------------------------------------------------------------
# Conteneur de la tâche Swarm mam_postgres sur ce nœud s'il existe, sinon service Compose « postgres ».
PG_CONTAINER=$(docker ps -q --filter "label=com.docker.swarm.service.name=${PROJECT}_postgres" | head -n1)
pg() { if [ -n "$PG_CONTAINER" ]; then docker exec -i "$PG_CONTAINER" "$@"; else docker compose exec -T postgres "$@"; fi; }
log "PostgreSQL : ${PG_CONTAINER:+conteneur Swarm $PG_CONTAINER}${PG_CONTAINER:-service Compose}"
DUMP="$DIR/mam-pg-$TS.dump"
pg sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' </dev/null >"$DUMP.part"
TABLES=$(pg pg_restore --list <"$DUMP.part" | grep -c 'TABLE DATA' || true)
if [ "${TABLES:-0}" -lt 1 ]; then
  rm -f "$DUMP.part"; log "ERREUR dump PostgreSQL illisible ou vide"; exit 1
fi
# Lecture complète : --list ne lit que le sommaire, des données abîmées passeraient.
pg pg_restore -f /dev/null <"$DUMP.part" || { rm -f "$DUMP.part"; log "ERREUR dump PostgreSQL abîmé"; exit 1; }
mv "$DUMP.part" "$DUMP"
log "OK postgres $DUMP ($(du -h "$DUMP" | cut -f1), $TABLES tables)"

# --- Médias (volume MinIO) ----------------------------------------------------------------------
if [ "$WITH_MEDIA" = 1 ]; then
  ARCHIVE="mam-media-$TS.tar.gz"
  # Image déjà présente (postgres:18-alpine fournit tar) ; volume monté en lecture seule.
  SRC=$(grep -h -m1 '^MINIO_DATA_DIR=' .env deploy/swarm/*.override.env 2>/dev/null | head -n1 | cut -d= -f2- | tr -d '"' || true)
  [[ "$SRC" == /* ]] || SRC="${PROJECT}_miniodata"
  log "médias : $SRC"
  docker run --rm --user 0 -v "$SRC:/data:ro" -v "$DIR:/backup" postgres:18-alpine \
    tar czf "/backup/$ARCHIVE.part" -C /data .
  docker run --rm --user 0 -v "$DIR:/backup" postgres:18-alpine \
    chown "$(id -u):$(id -g)" "/backup/$ARCHIVE.part"
  tar tzf "$DIR/$ARCHIVE.part" >/dev/null || { rm -f "$DIR/$ARCHIVE.part"; log "ERREUR archive médias illisible"; exit 1; }
  mv "$DIR/$ARCHIVE.part" "$DIR/$ARCHIVE"
  chmod 600 "$DIR/$ARCHIVE"  # créé dans un conteneur : l'umask local ne s'applique pas
  log "OK media $DIR/$ARCHIVE ($(du -h "$DIR/$ARCHIVE" | cut -f1))"
fi

# --- Rotation (uniquement les fichiers créés par ce script) --------------------------------------
find "$DIR" -maxdepth 1 -name 'mam-pg-*.dump' -mtime +"$RETENTION_DAYS" -print -delete | sed 's/^/rotation : /'
# find, et non ls : sans aucune archive, ls échoue et la sauvegarde, pourtant bonne, finirait en erreur.
find "$DIR" -maxdepth 1 -name 'mam-media-*.tar.gz' -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2- | tail -n +"$((MEDIA_KEEP + 1))" | while read -r old; do
  rm -f "$old"; echo "rotation : $old"
done
log "terminé"
