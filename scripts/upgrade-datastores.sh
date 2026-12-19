#!/usr/bin/env bash
# Montée de version des données : PostgreSQL 16 → 18 et Redis 7.4 → Valkey 9 (Compose et Swarm).
#
#   scripts/upgrade-datastores.sh --check      code 0 si les volumes sont utilisables par les images actuelles,
#                                              code 3 (avec le remède) s'ils doivent d'abord être migrés
#   scripts/upgrade-datastores.sh              migration (sur le nœud data, services de données arrêtés)
#   scripts/upgrade-datastores.sh --rollback   remet les volumes d'avant la migration (copies conservées)
#
# Pourquoi une migration : les fichiers de PostgreSQL ne passent pas d'une version majeure à l'autre, et l'image 18
# range ses données dans un sous-dossier (/var/lib/postgresql/18/docker) : démarrée sur un ancien volume, elle
# créerait une base VIDE à côté des anciennes données. Valkey ne lit pas le format RDB 12 de Redis 7.4 et refuse de
# démarrer. Le contrôle (--check) est appelé par scripts/install.sh et scripts/swarm.sh avant tout démarrage.
#
# Migration : dump complet (pg_dumpall, rôles et mots de passe compris) par un PostgreSQL 16 temporaire sans réseau,
# copie de chaque ancien volume (<volume>_pre_upgrade, pour le retour arrière), restauration dans PostgreSQL 18,
# comparaison du nombre de lignes de chaque table et du mot de passe du rôle applicatif. Redis : volume repris vide.
# Les files de tâches n'ont pas à être gardées : PostgreSQL est la source de vérité et le rattrapage
# (mam/reconcile.py) remet en file le travail en attente au démarrage. Aucun secret n'est lu ni affiché.
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT=${COMPOSE_PROJECT:-mam}
PG_VOL=${PROJECT}_pgdata
KV_VOL=${PROJECT}_redisdata
SUFFIX=_pre_upgrade
PG_OLD_IMAGE=postgres:16-alpine@sha256:32d89e53fae4fdd5b1dfc4d5b3bab30ddc63bc11828467ac89f80e4fcb9ae585
PG_NEW_IMAGE=postgres:18-alpine@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5
DIR=${BACKUP_DIR:-$HOME/mam-backups}
TOOL=alpine:3.22
log() { printf '%s upgrade-datastores %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERREUR $*" >&2; exit 1; }

vol_exists() { docker volume inspect "$1" >/dev/null 2>&1; }
in_vol() { local v=$1; shift; docker run --rm --network none -v "$v:/v" "$TOOL" sh -c "$*"; }

# Volume PostgreSQL de l'ancienne disposition : PG_VERSION à la racine (montage /var/lib/postgresql/data).
pg_needs_upgrade() { vol_exists "$PG_VOL" && in_vol "$PG_VOL" 'test -f /v/PG_VERSION'; }
# Données Redis 7.4 et suivants : en-tête RDB « REDIS0012 » ou plus (Redis 7.2 et moins : lisibles par Valkey).
kv_needs_upgrade() {
  vol_exists "$KV_VOL" && in_vol "$KV_VOL" 'for f in /v/dump.rdb /v/appendonlydir/*.rdb; do
      [ -f "$f" ] || continue; h=$(head -c 9 "$f"); case $h in REDIS00*) [ "${h#REDIS00}" -ge 12 ] && exit 0;; esac
    done; exit 1'
}

users_of() { docker ps -q --filter "volume=$1"; }

check() {
  local need=0
  if pg_needs_upgrade; then log "volume $PG_VOL : PostgreSQL $(in_vol "$PG_VOL" 'cat /v/PG_VERSION'), à migrer vers 18"; need=1; fi
  if kv_needs_upgrade; then log "volume $KV_VOL : données Redis 7.4 illisibles par Valkey, à migrer"; need=1; fi
  if [ "$need" = 1 ]; then
    log "remède : sauvegarder (scripts/backup.sh), arrêter la pile, puis scripts/upgrade-datastores.sh sur le nœud data (docs/deployment.md)"
    return 3
  fi
  return 0
}

stop_hint() {
  if docker info --format '{{.Swarm.LocalNodeState}}' 2>/dev/null | grep -q active && docker stack ls 2>/dev/null | grep -q "^$PROJECT "; then
    echo "scripts/swarm.sh rm"
  else
    echo "docker compose down"
  fi
}

counts() {   # counts CONTENEUR : « table nombre » de chaque table du schéma public, triées
  docker exec -i "$1" psql -U mam -d mam -Atq -F' ' <<'EOF'
SELECT format('SELECT %L, count(*) FROM %I.%I', table_name, table_schema, table_name) FROM information_schema.tables
 WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1 \gexec
EOF
}
role_hash() { docker exec "$1" psql -U mam -d mam -Atc "SELECT md5(string_agg(rolname || coalesce(rolpassword, ''), ',' ORDER BY rolname)) FROM pg_authid WHERE rolname NOT LIKE 'pg\_%'"; }
wait_pg() { local i; for i in $(seq 90); do docker exec "$1" pg_isready -U mam -d mam -q 2>/dev/null && return 0; sleep 1; done; return 1; }

copy_volume() {   # copy_volume SOURCE CIBLE : copie à l'identique (propriétaires, droits), cible créée vide
  vol_exists "$2" && die "le volume $2 existe déjà (migration précédente ?) : le vérifier puis le supprimer"
  docker volume create --label mam=true --label "mam.upgrade-of=$1" "$2" >/dev/null
  docker run --rm --network none -v "$1:/src:ro" -v "$2:/dst" "$TOOL" sh -c 'cp -a /src/. /dst/'
}
wipe_volume() { in_vol "$1" 'find /v -mindepth 1 -delete'; }

migrate() {
  check >/dev/null && { log "rien à migrer : volumes déjà au format de PostgreSQL 18 et Valkey"; return 0; }
  local busy; busy=$( { users_of "$PG_VOL"; users_of "$KV_VOL"; } | sort -u | tr '\n' ' ')
  [ -z "${busy// }" ] || die "conteneurs encore actifs sur les volumes de données ($busy) : $(stop_hint) d'abord"
  mkdir -p "$DIR"; chmod 700 "$DIR"
  local ts; ts=$(date -u +%Y%m%dT%H%M%SZ)
  local tmp=mam-upgrade-$ts

  if pg_needs_upgrade; then
    local dump="$DIR/mam-pgdumpall-16-$ts.sql"
    log "PostgreSQL : dump complet par un PostgreSQL 16 temporaire (sans réseau)"
    docker run -d --name "$tmp-pg16" --network none -v "$PG_VOL:/var/lib/postgresql/data" "$PG_OLD_IMAGE" >/dev/null
    trap 'docker rm -f "$tmp-pg16" "$tmp-pg18" >/dev/null 2>&1 || true' EXIT
    wait_pg "$tmp-pg16" || die "PostgreSQL 16 ne démarre pas sur $PG_VOL (docker logs $tmp-pg16)"
    counts "$tmp-pg16" > "$DIR/.counts16"; local roles16; roles16=$(role_hash "$tmp-pg16")
    (umask 077; docker exec "$tmp-pg16" pg_dumpall -U mam > "$dump.part")
    grep -q '^CREATE TABLE' "$dump.part" || die "dump vide ou illisible ($dump.part)"
    mv "$dump.part" "$dump"
    docker stop -t 60 "$tmp-pg16" >/dev/null; docker rm "$tmp-pg16" >/dev/null
    log "OK dump $dump ($(du -h "$dump" | cut -f1), $(wc -l < "$DIR/.counts16") tables)"

    log "PostgreSQL : copie de l'ancien volume dans ${PG_VOL}$SUFFIX (retour arrière)"
    copy_volume "$PG_VOL" "${PG_VOL}$SUFFIX"
    wipe_volume "$PG_VOL"

    log "PostgreSQL 18 : initialisation et restauration"
    # Mot de passe d'initialisation jetable : remplacé par celui d'origine, restauré avec les rôles par le dump.
    local initpw; initpw=$(head -c 18 /dev/urandom | od -An -tx1 | tr -d ' \n')
    docker run -d --name "$tmp-pg18" --network none -e POSTGRES_USER=mam -e POSTGRES_DB=mam \
      -e POSTGRES_PASSWORD="$initpw" -v "$PG_VOL:/var/lib/postgresql" "$PG_NEW_IMAGE" >/dev/null
    # L'image initialise la base avec un serveur provisoire, puis redémarre : attendre la fin de l'initialisation.
    local i; for i in $(seq 120); do docker logs "$tmp-pg18" 2>&1 | grep -q 'init process complete' && break; sleep 1; done
    wait_pg "$tmp-pg18" || die "PostgreSQL 18 ne démarre pas (docker logs $tmp-pg18) ; retour arrière : $0 --rollback"
    docker exec -i "$tmp-pg18" psql -U mam -d postgres -q < "$dump" > "$DIR/.restore.log" 2>&1 || true
    local errors; errors=$(grep 'ERROR' "$DIR/.restore.log" | grep -vE 'role "mam" already exists|database "mam" already exists' || true)
    [ -z "$errors" ] || die "erreurs de restauration (voir $DIR/.restore.log) : $errors ; retour arrière : $0 --rollback"
    counts "$tmp-pg18" > "$DIR/.counts18"
    cmp -s "$DIR/.counts16" "$DIR/.counts18" || die "nombres de lignes différents après restauration (diff $DIR/.counts16 $DIR/.counts18) ; retour arrière : $0 --rollback"
    [ "$(role_hash "$tmp-pg18")" = "$roles16" ] || die "rôles ou mots de passe différents après restauration ; retour arrière : $0 --rollback"
    docker exec "$tmp-pg18" psql -U mam -d mam -qc 'ANALYZE' >/dev/null
    docker stop -t 60 "$tmp-pg18" >/dev/null; docker rm "$tmp-pg18" >/dev/null; trap - EXIT
    rm -f "$DIR/.counts16" "$DIR/.counts18" "$DIR/.restore.log"
    log "OK PostgreSQL 18 : $(wc -l < "$dump" | tr -d ' ') lignes de dump restaurées, mêmes tables, mêmes lignes, mêmes rôles"
  fi

  if kv_needs_upgrade; then
    log "Redis : copie de l'ancien volume dans ${KV_VOL}$SUFFIX, volume repris vide pour Valkey"
    copy_volume "$KV_VOL" "${KV_VOL}$SUFFIX"
    wipe_volume "$KV_VOL"
    log "OK Valkey : files reconstruites depuis PostgreSQL au démarrage (rattrapage)"
  fi
  log "terminé. Démarrer la nouvelle version ; copies d'avant migration : ${PG_VOL}$SUFFIX, ${KV_VOL}$SUFFIX"
  log "(à supprimer après quelques jours sans incident : docker volume rm ${PG_VOL}$SUFFIX ${KV_VOL}$SUFFIX)"
}

rollback() {
  local v found=0 busy
  busy=$( { users_of "$PG_VOL"; users_of "$KV_VOL"; } | sort -u | tr '\n' ' ')
  [ -z "${busy// }" ] || die "conteneurs encore actifs sur les volumes de données ($busy) : $(stop_hint) d'abord"
  for v in "$PG_VOL" "$KV_VOL"; do
    vol_exists "$v$SUFFIX" || continue
    found=1
    log "$v : remise des données d'avant migration ($v$SUFFIX)"
    wipe_volume "$v"
    docker run --rm --network none -v "$v$SUFFIX:/src:ro" -v "$v:/dst" "$TOOL" sh -c 'cp -a /src/. /dst/'
  done
  [ "$found" = 1 ] || die "aucune copie ${PG_VOL}$SUFFIX ni ${KV_VOL}$SUFFIX : rien à remettre"
  log "terminé. Redéployer la version précédente de Theia (PostgreSQL 16, Redis 7.4) : git checkout <commit d'avant>"
  log "copies conservées ($PG_VOL$SUFFIX, $KV_VOL$SUFFIX) : les supprimer avant une nouvelle migration"
}

case "${1:-}" in
  --check) check ;;
  --rollback) rollback ;;
  "") migrate ;;
  *) die "usage : $0 [--check | --rollback]" ;;
esac
