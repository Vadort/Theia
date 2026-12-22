#!/usr/bin/env bash
# Gardien de PostgreSQL quand Theia a une réplique sur un worker (deploy/swarm/stack.replica.yml).
#
# Le même script tourne dans les deux conteneurs : « postgres » (manager) et « postgres-replica » (worker). Il lance
# PostgreSQL, le surveille, et décide seul de son rôle d'après l'état de l'autre base.
#
#   Base principale en panne, conteneur vivant (données abîmées, disque plein, processus figé) :
#     redémarrage tenté deux fois ; en cas d'échec, PostgreSQL étant arrêté ici, la réplique est promue, puis cette base
#     repart comme réplique de l'autre. Deux bases n'acceptent donc jamais d'écritures en même temps.
#   Machine de la base principale éteinte, en veille ou coupée du réseau :
#     PAS de promotion automatique : vue du worker, une machine en veille et une machine morte se ressemblent, et
#     promouvoir à tort donnerait deux bases différentes. Décision humaine : scripts/swarm.sh db-promote.
#   Ancienne base principale qui revient après une promotion : elle le constate et repart comme réplique ; ses anciennes
#     données restent à côté (18/docker.ancienne) jusqu'à la bascule suivante.
#
# Commandes (docker exec, voir scripts/swarm.sh db-status | db-switchover | db-promote) : status, switchover, promote.
# Variables : HA_ROLE (primary | replica : rôle à la première installation), HA_PEER (nom de l'autre base),
#             HA_SYNC_MAX_AGE (secondes depuis la dernière réplique à jour, au-delà : pas de bascule automatique).
set -uo pipefail

ROOT=/var/lib/postgresql
DATA=${PGDATA:-$ROOT/18/docker}
HA=$ROOT/ha                                    # petits fichiers d'état, dans le volume de la base
OLD=$DATA.ancienne
NEW=$DATA.copie
BUSY=/tmp/ha-busy                              # copie en cours : conteneur considéré en bonne santé
PEER=${HA_PEER:?nom du service de la seconde base}
ROLE0=${HA_ROLE:?primary ou replica}
DB_USER=${POSTGRES_USER:-mam}
DB=${POSTGRES_DB:-mam}
SLOT=theia_$ROLE0                              # emplacement de réplication de CETTE base, créé sur l'autre
SYNC_MAX_AGE=${HA_SYNC_MAX_AGE:-120}
TICK=${HA_TICK:-2}
STALL=${HA_STALL_SECONDS:-120}                 # réplique qui ne reçoit plus rien : recopiée au bout de ce délai
HANG=${HA_HANG_SECONDS:-30}                    # base principale qui ne répond plus : relancée au bout de ce délai

log() { printf '%s ha %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
password() { cat "${POSTGRES_PASSWORD_FILE:-/run/secrets/postgres_password}"; }
now() { date +%s; }
as_pg() { gosu postgres "$@"; }
local_sql() { timeout 10 psql -h /var/run/postgresql -U "$DB_USER" -d "$DB" -XAtqc "$1" 2>/dev/null; }
peer_sql() {   # peer_sql REQUÊTE [DÉLAI]
  PGPASSWORD=$(password) PGCONNECT_TIMEOUT=3 timeout "${2:-8}" psql -h "$PEER" -U "$DB_USER" -d "$DB" -XAtqc "$1" 2>/dev/null
}

# État de l'autre base : « primary LIGNÉE », « standby LIGNÉE » ou « down ». La lignée (timeline) augmente à chaque
# promotion : entre deux bases qui se disent principales, la plus élevée est la bonne.
TIMELINE_SQL="select case when pg_is_in_recovery() then 'standby' else 'primary' end || ' ' ||
  greatest((select timeline_id from pg_control_checkpoint()), case when pg_is_in_recovery() then 0
  else ('x' || substr(pg_walfile_name(pg_current_wal_lsn()), 1, 8))::bit(32)::int end)"
peer_state() { local s; s=$(peer_sql "$TIMELINE_SQL"); printf '%s' "${s:-down}"; }
has_data() { [ -s "$DATA/PG_VERSION" ]; }
is_standby() { [ -f "$DATA/standby.signal" ]; }
local_timeline() {
  local t; t=$(local_sql "$TIMELINE_SQL"); t=${t#* }
  # Base arrêtée : dernière lignée connue de son fichier de contrôle.
  [ -n "$t" ] || t=$(as_pg pg_controldata "$DATA" 2>/dev/null | awk -F: '/Latest checkpoint.s TimeLineID/ {gsub(/ /, "", $2); print $2}')
  printf '%s' "${t:-0}"
}

# --- PostgreSQL : démarrage et arrêt --------------------------------------------------------------------------
PID="" READY_AT=0                              # READY_AT : depuis quand PostgreSQL accepte les connexions
alive() { [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; }
start_pg() {
  local extra=(-c hba_file=/etc/theia/pg_hba.conf -c wal_level=replica -c max_wal_senders=10 -c max_replication_slots=10
               -c hot_standby=on -c "max_slot_wal_keep_size=${HA_WAL_KEEP:-2GB}" -c wal_log_hints=on -c "cluster_name=theia-$ROLE0" -c password_encryption=scram-sha-256)
  if is_standby; then
    printf '%s:5432:*:%s:%s\n' "$PEER" "$DB_USER" "$(password | sed 's/[\\:]/\\&/g')" >"$HA/pgpass"
    chown postgres "$HA/pgpass"; chmod 600 "$HA/pgpass"
    extra+=(-c "primary_conninfo=host=$PEER port=5432 user=$DB_USER passfile=$HA/pgpass application_name=$SLOT connect_timeout=5 keepalives_idle=20 keepalives_interval=5 keepalives_count=3"
            -c "primary_slot_name=$SLOT" -c recovery_target_timeline=latest)
  fi
  docker-entrypoint.sh "${CMD[@]}" "${extra[@]}" &
  PID=$! READY_AT=0
}
stop_pg() {   # stop_pg [SIGNAL] : INT (propre, défaut) puis arrêt forcé ; rend la main une fois PostgreSQL arrêté
  alive && kill -"${1:-INT}" "$PID" 2>/dev/null
  local i; for i in $(seq 1 "${HA_STOP_SECONDS:-45}"); do pgrep -x postgres >/dev/null || break; sleep 1; done
  pkill -9 -x postgres 2>/dev/null; sleep 0.2
  wait "$PID" 2>/dev/null; PID=""
  ! pgrep -x postgres >/dev/null                # processus bloqué dans le noyau : arrêt NON confirmé
}
on_term() { log "arrêt demandé"; stop_pg INT; exit 0; }
trap on_term TERM INT

# --- Copie complète depuis l'autre base --------------------------------------------------------------------------
clone() {   # clone garder|jeter : que faire des données présentes, une fois la copie réussie
  touch "$BUSY"
  log "copie complète de la base depuis « $PEER »"
  peer_sql "select pg_create_physical_replication_slot('$SLOT') where not exists (select 1 from pg_replication_slots where slot_name = '$SLOT')" >/dev/null
  rm -rf "$NEW"; mkdir -p "$(dirname "$DATA")"; install -d -o postgres -m 700 "$NEW"
  PGPASSWORD=$(password) PGCONNECT_TIMEOUT=5 gosu postgres pg_basebackup -h "$PEER" -U "$DB_USER" -D "$NEW" -X stream -S "$SLOT" -c fast
  if [ $? != 0 ] || [ ! -s "$NEW/PG_VERSION" ]; then
    rm -rf "$NEW"; log "copie en échec : nouvel essai"; rm -f "$BUSY"; return 1
  fi
  as_pg touch "$NEW/standby.signal"
  if [ "$1" = garder ] && has_data; then rm -rf "$OLD"; mv "$DATA" "$OLD"; else rm -rf "$DATA"; fi
  mv "$NEW" "$DATA"
  rm -f "$HA/fenced" "$HA/synced"
  log "copie terminée : cette base suit « $PEER »"
  rm -f "$BUSY"
}
become_standby() {   # ancienne base principale : repart comme réplique (données d'avant gardées à côté)
  until clone garder; do sleep 5; case "$(peer_state)" in primary*) ;; *) return 1 ;; esac; done
}

# --- Bascule ---------------------------------------------------------------------------------------------------------
synced_recently() {   # la réplique était à jour peu avant la panne
  local t; t=$(cat "$HA/synced" 2>/dev/null || echo 0)
  [ $(( ${1:-$(now)} - t )) -le "$SYNC_MAX_AGE" ]
}
promote_peer() {   # PostgreSQL est arrêté ici : marque posée d'abord, pour ne jamais repartir seul en écriture ensuite
  touch "$HA/fenced"; sync "$HA" 2>/dev/null
  peer_sql "select pg_promote(true, 60)" 70 >/dev/null
  local i; for i in 1 2 3 4 5; do case "$(peer_state)" in primary*) return 0 ;; esac; sleep 1; done
  return 1
}
failover() {   # failover DÉBUT_DE_LA_PANNE
  if [ ! -e "$HA/fenced" ]; then
    case "$(peer_state)" in
      standby*) ;;
      primary*) become_standby; return ;;
      *) log "ERREUR base principale en panne et réplique injoignable : pas de bascule"; return 1 ;;
    esac
    synced_recently "$1" || { log "ERREUR base principale en panne mais réplique en retard : pas de bascule automatique (scripts/swarm.sh db-promote pour l'accepter)"; return 1; }
  fi
  log "BASCULE : « $PEER » devient la base principale"
  promote_peer || { log "ERREUR promotion de « $PEER » non confirmée"; return 1; }
  log "BASCULE terminée : « $PEER » est la base principale"
  become_standby
}

# Avant chaque démarrage : quel est mon rôle ?
settle() {
  local peer mine theirs
  while :; do
    peer=$(peer_state)
    if ! has_data; then
      case "$peer" in
        primary*) clone jeter && return 0 ;;
        standby*)                                  # données perdues ici, l'autre base les a : elle devient principale
          if [ "$ROLE0" = primary ]; then
            log "données absentes : « $PEER » les a et devient la base principale"; promote_peer; fi ;;
        *) if [ "$ROLE0" = primary ] && [ ! -e "$HA/fenced" ] && [ ! -e "$HA/installed" ]; then
             log "première installation"; return 0; fi
           log "en attente de « $PEER » (aucune donnée ici)" ;;
      esac
      touch "$BUSY"; sleep 5; continue
    fi
    is_standby && { rm -f "$HA/fenced"; return 0; }
    case "$peer" in
      primary*)
        theirs=${peer#* }; mine=$(local_timeline)
        if [ "$theirs" -gt "$mine" ] || [ -e "$HA/fenced" ]; then become_standby && return 0
        elif [ "$theirs" -lt "$mine" ]; then return 0
        else log "ERREUR deux bases principales de même lignée : intervention nécessaire"; [ "$ROLE0" = primary ] && return 0; fi ;;
      standby*)                                     # promotion jamais faite : cette base reste principale
        [ -e "$HA/fenced" ] || return 0
        sleep 30                                    # promotion peut-être encore en cours : vérifiée une seconde fois
        case "$(peer_state)" in standby*) rm -f "$HA/fenced"; return 0 ;; esac; continue ;;
      *) [ -e "$HA/fenced" ] || return 0            # l'autre base est éteinte : fonctionnement normal
         log "bascule précédente non confirmée et « $PEER » injoignable : attente" ;;
    esac
    touch "$BUSY"; sleep 5
  done
}

# --- Surveillance ----------------------------------------------------------------------------------------------------
supervise() {
  local fails=0 broken=0 hang=0 stalled=0 tick=0 rc st peer role
  settle; rm -f "$BUSY"; start_pg
  while :; do
    sleep "$TICK" & wait $!
    tick=$((tick + 1))
    role=primary; is_standby && role=standby

    # Processus arrêté
    if ! alive; then
      wait "$PID"; rc=$?
      [ "$broken" != 0 ] || broken=$(now)
      fails=$((fails + 1))
      log "PostgreSQL ($role) arrêté (code $rc), échec $fails"
      pkill -9 -x postgres 2>/dev/null
      if [ "$fails" -gt 2 ]; then
        if [ "$role" = primary ]; then failover "$broken" || { sleep 5; exit 1; }
        else case "$(peer_state)" in primary*) clone jeter || true ;; *) sleep 5; exit 1 ;; esac; fi
        fails=0 broken=0
      fi
      settle; rm -f "$BUSY"; start_pg; continue
    fi

    # Processus vivant : répond-il ? (1 : démarrage ou reprise en cours, on attend ; 2 : aucune réponse)
    timeout 5 pg_isready -q -h /var/run/postgresql -U "$DB_USER" -d "$DB"; st=$?
    if [ "$st" = 0 ]; then
      hang=0; touch "$HA/installed"
      [ "$READY_AT" != 0 ] || READY_AT=$(now)
      [ $(( $(now) - READY_AT )) -lt 60 ] || { fails=0 broken=0; }
    elif [ "$st" != 1 ]; then
      hang=$((hang + TICK + 1))
      # Jamais prête depuis son lancement : création de la base ou préparation des fichiers, laissée 10 min.
      if [ "$hang" -ge "$([ "$READY_AT" != 0 ] && echo "$HANG" || echo 600)" ]; then
        log "PostgreSQL ($role) ne répond plus depuis $hang s : arrêt forcé"
        [ "$broken" != 0 ] || broken=$(( $(now) - hang ))
        hang=0; stop_pg KILL || { log "ERREUR arrêt non confirmé (disque bloqué ?) : pas de bascule"; continue; }
        fails=$((fails + 1))
        if [ "$fails" -gt 2 ] && [ "$role" = primary ]; then failover "$broken" || { sleep 5; exit 1; }; fails=0 broken=0; fi
        settle; rm -f "$BUSY"; start_pg; continue
      fi
    fi
    [ "$st" = 0 ] && [ $((tick % 3)) = 0 ] || continue

    if [ "$role" = primary ]; then
      # Réplique à jour (moins de 16 Mo de retard) : date retenue, condition d'une bascule automatique.
      [ "$(local_sql "select count(*) from pg_stat_replication where state = 'streaming' and pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) < 16777216")" -ge 1 ] 2>/dev/null \
        && now >"$HA/synced"
      # Bascule demandée : arrêt propre (tout est transmis à la réplique), puis promotion.
      if [ -e "$HA/switchover" ]; then
        rm -f "$HA/switchover"; log "bascule demandée : arrêt propre de cette base"
        if stop_pg INT; then
          if promote_peer; then log "BASCULE terminée : « $PEER » est la base principale"; else log "ERREUR promotion non confirmée"; fi
        fi
        settle; rm -f "$BUSY"; start_pg; fails=0 broken=0; continue
      fi
      # L'autre base a été promue pendant une coupure : celle-ci s'arrête aussitôt.
      peer=$(peer_state)
      if [ "${peer% *}" = primary ] && [ "${peer#* }" -gt "$(local_timeline)" ]; then
        log "« $PEER » est la nouvelle base principale : arrêt des écritures ici"
        stop_pg INT; touch "$HA/fenced"; settle; rm -f "$BUSY"; start_pg
      fi
    else
      # Réplique : reçoit-elle les modifications ? Sinon, et si l'autre base répond, copie refaite.
      if [ "$(local_sql "select count(*) from pg_stat_wal_receiver where status = 'streaming'")" = 1 ]; then stalled=0
      elif [[ "$(peer_state)" == primary* ]]; then
        # Emplacement absent (base principale restaurée ou refaite) : recréé.
        peer_sql "select pg_create_physical_replication_slot('$SLOT') where not exists (select 1 from pg_replication_slots where slot_name = '$SLOT')" >/dev/null
        [ "$stalled" != 0 ] || stalled=$(now)
        if [ $(( $(now) - stalled )) -ge "$STALL" ]; then
          log "réplique sans nouvelles depuis $STALL s alors que « $PEER » répond : copie refaite"
          stop_pg INT; until clone jeter; do sleep 10; done
          stalled=0; start_pg
        fi
      else stalled=0; fi
    fi
  done
}

# --- Commandes ----------------------------------------------------------------------------------------------------------
case "${1:-}" in
  status)
    if [ "$(local_sql 'select pg_is_in_recovery()')" = f ]; then
      echo "principale $(local_sql "select coalesce(string_agg(state || ' ' || pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)::bigint, ','), 'sans-replique') from pg_stat_replication")"
    elif [ "$(local_sql 'select pg_is_in_recovery()')" = t ]; then
      echo "réplique $(local_sql "select coalesce((select status from pg_stat_wal_receiver), 'sans-lien')")"
    else echo "arrêtée"; exit 1; fi ;;
  switchover)
    [ "$(local_sql 'select pg_is_in_recovery()')" = f ] || { echo "cette base n'est pas la principale"; exit 1; }
    [ "$(local_sql "select count(*) from pg_stat_replication where state = 'streaming' and pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) < 16777216")" -ge 1 ] \
      || { echo "réplique absente ou en retard : bascule refusée"; exit 1; }
    touch "$HA/switchover"; echo "bascule demandée" ;;
  promote)
    [ "$(local_sql 'select pg_is_in_recovery()')" = t ] || { echo "cette base n'est pas une réplique"; exit 1; }
    case "$(peer_state)" in primary*) echo "la base principale répond encore : utiliser switchover"; exit 1 ;; esac
    [ "$(local_sql 'select pg_promote(true, 60)')" = t ] && echo "promue" || { echo "promotion en échec"; exit 1; } ;;
  *)
    CMD=("$@"); mkdir -p "$HA"; chown postgres "$HA" "$ROOT" 2>/dev/null; rm -f "$BUSY" "$HA/switchover"
    supervise ;;
esac
