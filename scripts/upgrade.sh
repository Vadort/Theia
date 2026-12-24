#!/usr/bin/env bash
# Mise à jour de Theia (Docker Swarm ou Compose), avec sauvegarde avant et test complet après.
#
#   scripts/upgrade.sh                 met à jour : nouveautés affichées, confirmation, sauvegarde, images, base,
#                                      services, test
#   scripts/upgrade.sh --check         montre les nouveautés et l'état actuel ; ne change rien
#   scripts/upgrade.sh --test          teste l'installation : services, puis dépôt d'une courte vidéo, vignette, proxy,
#                                      recherche et suppression (compte, dossier et vidéo de test effacés à la fin)
#   scripts/upgrade.sh --rollback      revient à la version d'avant la dernière mise à jour
#
# Options : --yes (sans question), --no-fetch (installe la version déjà présente dans ce dossier, sans « git pull »).
# À lancer dans le dossier de Theia ; en Swarm, sur le manager qui porte la base. Aucun secret n'est lu ni affiché.
# Variables : BACKUP_DIR (~/mam-backups : sauvegardes, et « upgrade.state » : version précédente), COMPOSE_PROJECT (mam),
# UPGRADE_MIN_FREE_GB (place libre exigée pour Docker, défaut 15).
set -euo pipefail
cd "$(dirname "$0")/.."

PROJECT=${COMPOSE_PROJECT:-mam}
DIR=${BACKUP_DIR:-$HOME/mam-backups}
STATE=$DIR/upgrade.state
MIN_FREE_GB=${UPGRADE_MIN_FREE_GB:-15}
ACTION=upgrade YES=0 FETCH=1

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
log() { printf '%s\n' "$*"; }
die() { printf '\033[31mERREUR\033[0m %s\n' "$*" >&2; exit 1; }
confirm() {
  [ "$YES" = 0 ] || return 0
  [ -t 0 ] || die "confirmation impossible sans terminal : ajouter --yes"
  local a; read -r -p "$1 [o/N] " a; [[ "$a" =~ ^[oOyY] ]] || { log "Abandon : rien n'a été changé."; exit 0; }
}

# --- Installation : Swarm (prod ou local) ou Compose ------------------------------------------------------------------
service_exists() { docker service inspect "${PROJECT}_$1" >/dev/null 2>&1; }
detect() {
  docker info >/dev/null 2>&1 || die "Docker ne répond pas"
  if service_exists api; then
    MODE=swarm
    if service_exists traefik; then ENVIRONMENT=prod; else ENVIRONMENT=local; fi
  elif [ -n "$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.service=api)" ]; then
    MODE=compose ENVIRONMENT=""
  else die "Theia ne tourne pas sur ce serveur (première installation : scripts/install.sh)"; fi
}
api_container() {
  local id
  if [ "$MODE" = swarm ]; then id=$(docker ps -q --filter "label=com.docker.swarm.service.name=${PROJECT}_api" --filter status=running | head -n1)
  else id=$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.service=api | head -n1); fi
  [ -n "$id" ] || die "aucun conteneur api sur ce serveur : lancer ce script sur un nœud qui exécute ${PROJECT}_api"
  echo "$id"
}
running_version() {   # commit des images en service (Swarm : étiquette de l'image ; Compose : version notée, sinon ce dossier)
  local tag
  if [ "$MODE" = swarm ]; then
    tag=$(docker service inspect "${PROJECT}_api" --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}'); tag=${tag%%@*}; tag=${tag##*:}
  else tag=$(state_get current); fi
  git rev-parse --verify -q "$tag^{commit}" || git rev-parse HEAD
}
db_revision() { docker exec "$(api_container)" python -c '
from sqlalchemy import text
from mam.db import get_session
with get_session() as db: print(db.scalar(text("SELECT version_num FROM alembic_version")))' 2>/dev/null | tail -n1; }
public_url() {   # adresse contrôlée par « verify » : https://MAM_HOST en production
  local host; [ "$ENVIRONMENT" = prod ] || return 0
  host=$(cat deploy/swarm/production.env deploy/swarm/{local,prod}.override.env 2>/dev/null | sed -n 's/^MAM_HOST=//p' | tail -n1 | tr -d "\"'")
  [ -z "$host" ] || echo "https://$host"
}

# --- Version précédente (retour en arrière) -----------------------------------------------------------------------------
state_get() { sed -n "s/^$1=//p" "$STATE" 2>/dev/null | tail -n1; }
state_write() {   # previous revision branch current
  (umask 077; mkdir -p "$DIR"; printf 'previous=%s\nrevision=%s\nbranch=%s\ncurrent=%s\n' "$@" >"$STATE.part"; mv "$STATE.part" "$STATE")
}

# --- Étapes ---------------------------------------------------------------------------------------------------------------
requirements() {
  [ -z "$(git status --porcelain --untracked-files=no)" ] || { git status --short --untracked-files=no; die "fichiers modifiés dans ce dossier : les enregistrer (git commit) ou les annuler avant la mise à jour"; }
  local free; free=$(df -Pk "$(docker info --format '{{.DockerRootDir}}')" 2>/dev/null | awk 'NR==2{print int($4/1048576)}') || free=""
  [ -z "$free" ] || [ "$free" -ge "$MIN_FREE_GB" ] || die "$free Go libres pour Docker, $MIN_FREE_GB demandés (docker image prune, docker builder prune)"
}
verify_services() {
  if [ "$MODE" = swarm ]; then local url; url=$(public_url); scripts/swarm.sh verify ${url:+"$url"}
  else
    local bad; bad=$(docker compose ps -a --format '{{.Service}} {{.State}} {{.Health}} {{.ExitCode}}' | awk '!($2=="running" && $3!="unhealthy" || $2=="exited" && $4=="0")')
    [ -z "$bad" ] || { log "Services en défaut :"; log "$bad"; return 1; }
    log "OK  services Compose démarrés"
  fi
}
self_test() {
  local id; id=$(api_container)
  docker exec "$id" python -m mam.cli selftest --help >/dev/null 2>&1 \
    || { log "Parcours de test absent de cette version : seuls les services sont contrôlés."; return 0; }
  docker exec "$id" python -m mam.cli selftest
}
run_tests() { step "Test : services"; verify_services && { step "Test : parcours d'une vidéo"; self_test; }; }
install_version() {   # images, base et services de la version présente dans ce dossier
  if [ "$MODE" = swarm ]; then
    step "Images"; if [ -n "${REUSE_IMAGES:-}" ]; then log "déjà présentes : $REUSE_IMAGES"; else scripts/swarm.sh build; fi
    step "Secrets et base"; scripts/swarm.sh secrets; [ "$ACTION" = rollback ] || scripts/swarm.sh migrate
    step "Services"; scripts/swarm.sh deploy "$ENVIRONMENT"
  else step "Images, base et services"; scripts/install.sh --yes; fi
}
show_news() {   # $1 : version en service, $2 : nouvelle version
  log "En service : $(git log -1 --format='%h du %cs' "$1")"
  log "Nouvelle   : $(git log -1 --format='%h du %cs' "$2")"
  local n; n=$(git rev-list --count "$1..$2")
  log ""; git log --format='  - %s' -n 25 "$1..$2"; [ "$n" -le 25 ] || log "  … et $((n - 25)) autres"
}

# --- Actions --------------------------------------------------------------------------------------------------------------
find_target() {   # TARGET : version à installer ; BRANCH : branche suivie (même après un retour en arrière)
  BRANCH=$(git symbolic-ref -q --short HEAD || state_get branch)
  [ -n "$BRANCH" ] || die "aucune branche suivie : git switch BRANCHE d'abord"
  TARGET=$(git rev-parse HEAD)
  [ "$FETCH" = 1 ] || return 0
  git fetch -q origin "$BRANCH" || die "GitHub injoignable (ou --no-fetch pour installer la version de ce dossier)"
  TARGET=$(git rev-parse FETCH_HEAD)
  if git merge-base --is-ancestor "$TARGET" HEAD; then TARGET=$(git rev-parse HEAD)
  elif ! git merge-base --is-ancestor HEAD "$TARGET"; then die "ce dossier contient des commits absents de origin/$BRANCH : les envoyer ou les retirer d'abord"; fi
}
do_check() {
  find_target; local now; now=$(running_version)
  step "Version"
  if [ "$now" = "$TARGET" ]; then log "À jour : $(git log -1 --format='%h du %cs' "$now")"; else show_news "$now" "$TARGET"; fi
  step "État actuel"; verify_services
}
do_upgrade() {
  requirements; find_target; local now revision; now=$(running_version)
  if [ "$now" = "$TARGET" ]; then log "Déjà à jour : $(git log -1 --format='%h du %cs' "$now"). Tester : scripts/upgrade.sh --test"; return 0; fi
  step "Nouveautés"; show_news "$now" "$TARGET"; log ""
  confirm "Mettre à jour maintenant ? Les travaux en cours sont repris ensuite."
  step "État avant la mise à jour"; verify_services || die "l'installation actuelle a un problème : le régler d'abord (rien n'a été changé)"
  step "Sauvegarde"; scripts/backup.sh || die "sauvegarde en échec : rien n'a été changé"
  revision=$(db_revision || true); [ -n "$revision" ] || die "version de la base illisible (rien n'a été changé)"
  state_write "$now" "$revision" "$BRANCH" "$now"
  if [ "$TARGET" != "$(git rev-parse HEAD)" ]; then
    git symbolic-ref -q HEAD >/dev/null || git switch -q "$BRANCH"
    git merge -q --ff-only "$TARGET"
  fi
  if ! install_version || ! run_tests; then
    log ""; die "mise à jour incomplète, voir ci-dessus. Revenir en arrière : scripts/upgrade.sh --rollback"
  fi
  state_write "$now" "$revision" "$BRANCH" "$TARGET"
  log ""; log "Theia est à jour ($(git rev-parse --short HEAD)) et testée. Revenir en arrière : scripts/upgrade.sh --rollback"
}
do_rollback() {
  requirements
  local previous revision branch now; previous=$(state_get previous); revision=$(state_get revision); branch=$(state_get branch)
  [ -n "$previous" ] && [ -n "$revision" ] || die "aucune mise à jour faite par ce script : rien à annuler ($STATE absent)"
  git rev-parse --verify -q "$previous^{commit}" >/dev/null || die "version $previous introuvable dans ce dossier"
  now=$(running_version); log "Retour : $(git log -1 --format='%h du %cs' "$now") → $(git log -1 --format='%h du %cs' "$previous")"
  local current; current=$(db_revision || true); [ -n "$current" ] || die "version de la base illisible"
  if [ "$current" != "$revision" ]; then
    log "La structure de la base change ($current → $revision) : les données propres à la nouvelle version seront perdues."
    log "Les médias ne sont pas touchés, et la base actuelle est sauvegardée avant."
  fi
  confirm "Revenir à cette version ?"
  step "Sauvegarde"; scripts/backup.sh || die "sauvegarde en échec : rien n'a été changé"
  if [ "$current" != "$revision" ]; then
    step "Base"; docker exec "$(api_container)" alembic downgrade "$revision" || die "retour de la base refusé : restaurer la sauvegarde faite avant la mise à jour (scripts/restore.sh --list)"
  fi
  git switch -q --detach "$previous"
  REUSE_IMAGES=""
  if [ "$MODE" = swarm ]; then
    local tag; tag=$(git rev-parse --short HEAD)
    if docker image inspect "mam-runtime:$tag" "mam-media:$tag" "mam-mounter:$tag" >/dev/null 2>&1; then REUSE_IMAGES=$tag; fi
  fi
  install_version || die "retour incomplet, voir ci-dessus"
  state_write "$previous" "$revision" "$branch" "$previous"
  run_tests || die "version précédente en place, mais un contrôle échoue (ci-dessus)"
  log ""; log "Version précédente en place ($(git rev-parse --short HEAD)). La prochaine mise à jour repartira de la branche $branch."
}

main() {
  local a
  for a in "$@"; do
    case "$a" in
      --check) ACTION=check ;; --test) ACTION=test ;; --rollback) ACTION=rollback ;;
      --yes) YES=1 ;; --no-fetch) FETCH=0 ;;
      -h|--help) sed -n '2,/^set -euo/p' scripts/upgrade.sh | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
      *) die "option inconnue : $a (voir --help)" ;;
    esac
  done
  detect
  exec 8>"${TMPDIR:-/tmp}/theia-upgrade-$(id -u).lock"; flock -n 8 || die "une mise à jour est déjà en cours"
  case "$ACTION" in
    check) do_check ;; upgrade) do_upgrade ;; rollback) do_rollback ;;
    test) run_tests || die "un contrôle échoue (ci-dessus)"; log ""; log "Installation testée : tout fonctionne." ;;
  esac
}
# Dernière ligne lue d'un bloc : la mise à jour peut remplacer ce fichier pendant qu'il s'exécute.
main "$@"; exit
