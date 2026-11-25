#!/usr/bin/env bash
# Sauvegarde de la pile Compose : PostgreSQL (source de vérité) et, en option, les médias MinIO.
#   scripts/backup.sh                 dump PostgreSQL vérifié, rotation
#   scripts/backup.sh --with-media    + archive du volume MinIO (originaux et dérivés)
# Elasticsearch n'est pas sauvegardé : l'index se reconstruit depuis PostgreSQL (mam.cli reindex).
# Redis n'est pas sauvegardé : files de tâches, rattrapées par le reconcile depuis PostgreSQL.
#
# Variables : BACKUP_DIR (défaut ~/mam-backups), BACKUP_RETENTION_DAYS (dumps, défaut 7),
#             BACKUP_MEDIA_KEEP (archives médias conservées, défaut 2), COMPOSE_PROJECT (défaut mam).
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
DUMP="$DIR/mam-pg-$TS.dump"
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' </dev/null >"$DUMP.part"
TABLES=$(docker compose exec -T postgres pg_restore --list <"$DUMP.part" | grep -c 'TABLE DATA' || true)
if [ "${TABLES:-0}" -lt 1 ]; then
  rm -f "$DUMP.part"; log "ERREUR dump PostgreSQL illisible ou vide"; exit 1
fi
mv "$DUMP.part" "$DUMP"
log "OK postgres $DUMP ($(du -h "$DUMP" | cut -f1), $TABLES tables)"

# --- Médias (volume MinIO) ----------------------------------------------------------------------
if [ "$WITH_MEDIA" = 1 ]; then
  ARCHIVE="mam-media-$TS.tar.gz"
  # Image déjà présente (postgres:16-alpine fournit tar) ; volume monté en lecture seule.
  docker run --rm --user 0 -v "${PROJECT}_miniodata:/data:ro" -v "$DIR:/backup" postgres:16-alpine \
    tar czf "/backup/$ARCHIVE.part" -C /data .
  docker run --rm --user 0 -v "$DIR:/backup" postgres:16-alpine \
    chown "$(id -u):$(id -g)" "/backup/$ARCHIVE.part"
  tar tzf "$DIR/$ARCHIVE.part" >/dev/null || { rm -f "$DIR/$ARCHIVE.part"; log "ERREUR archive médias illisible"; exit 1; }
  mv "$DIR/$ARCHIVE.part" "$DIR/$ARCHIVE"
  chmod 600 "$DIR/$ARCHIVE"  # créé dans un conteneur : l'umask local ne s'applique pas
  log "OK media $DIR/$ARCHIVE ($(du -h "$DIR/$ARCHIVE" | cut -f1))"
fi

# --- Rotation (uniquement les fichiers créés par ce script) --------------------------------------
find "$DIR" -maxdepth 1 -name 'mam-pg-*.dump' -mtime +"$RETENTION_DAYS" -print -delete | sed 's/^/rotation : /'
ls -1t "$DIR"/mam-media-*.tar.gz 2>/dev/null | tail -n +"$((MEDIA_KEEP + 1))" | while read -r old; do
  rm -f "$old"; echo "rotation : $old"
done
log "terminé"
