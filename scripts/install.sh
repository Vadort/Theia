#!/usr/bin/env bash
# Installation de Theia sur un serveur unique avec Docker Compose. Guide complet : docs/installation.md.
#
#   scripts/install.sh [options]          installe ou met à niveau la pile Compose du dossier courant du dépôt
#   scripts/install.sh --check            vérifie seulement les prérequis (aucune modification)
#
# Options (toutes facultatives ; une nouvelle exécution reprend les valeurs déjà présentes dans .env) :
#   --api-bind ADRESSE       adresse d'écoute de l'interface et de l'API sur l'hôte (défaut 0.0.0.0 : réseau local)
#   --api-port PORT          port publié de l'interface et de l'API (défaut 8000)
#   --storage-root CHEMIN    dossier de l'hôte où les stockages SMB/NFS sont montés (défaut /srv/mam/storages)
#   --env NOM                environnement inscrit dans les logs : production (défaut), staging, development
#   --ffmpeg-max N           conteneurs FFmpeg simultanés, 1 à 8 (défaut 2)
#   --ingest-bind ADRESSE    adresse d'écoute des ports SRT (défaut 127.0.0.1 ; 0.0.0.0 pour recevoir du réseau)
#   --ingest-ports MIN-MAX   plage de ports UDP SRT (défaut 9000-9003)
#   --public-host HÔTE       IP ou nom du serveur affiché aux émetteurs SRT et dans les liens (défaut : IP détectée)
#   --with-logs              ajoute Kibana + Filebeat (docker-compose.logs.yml)
#   --with-monitoring        ajoute Grafana, Prometheus, exporters (implique --with-logs)
#   --no-build               ne reconstruit pas les images (relance seule)
#   --no-start               prépare la configuration sans démarrer la pile
#   -y, --yes                pas de question (exécution automatisée)
#   --check                  prérequis seulement
#
# Ce que fait le script, dans l'ordre : prérequis → .env (secrets aléatoires, jamais affichés) → override des
# ports → dossier des stockages → construction des images → démarrage (migrations appliquées par l'api) →
# comptes des logs/supervision → vérification (/health, /ready, page de première configuration).
#
# Idempotent : un .env existant n'est jamais réécrit (seules les variables absentes sont ajoutées) ; un override
# écrit à la main (sans la marque du script) n'est jamais remplacé ; les images, volumes et données sont conservés.
# Ne touche ni au pare-feu, ni à Docker lui-même, ni à des stockages : ces points restent manuels (voir la fin).
# Ne crée aucun compte applicatif : l'administrateur initial se crée dans le navigateur (page de configuration).
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)

# --- Affichage --------------------------------------------------------------------------------------------
STEP=0
step() { STEP=$((STEP + 1)); printf '\n\033[1m[%d] %s\033[0m\n' "$STEP" "$*"; }
ok()   { printf '  \033[32mOK\033[0m    %s\n' "$*"; }
info() { printf '  ..    %s\n' "$*"; }
warn() { printf '  \033[33mATTENTION\033[0m %s\n' "$*"; WARNINGS+=("$*"); }
die()  { printf '\n\033[31mERREUR\033[0m %s\n' "$*" >&2; exit 1; }
WARNINGS=()
MANUAL=()

# --- Options -----------------------------------------------------------------------------------------------
API_BIND= API_PORT= STORAGE_ROOT= MAM_ENV_OPT= FFMPEG_MAX= INGEST_BIND_OPT= INGEST_PORTS= PUBLIC_HOST=
WITH_LOGS=0 WITH_MON=0 BUILD=1 START=1 YES=0 CHECK_ONLY=0
need_arg() { [ -n "${2:-}" ] || die "option $1 : valeur manquante"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --api-bind) need_arg "$@"; API_BIND=$2; shift ;;
    --api-port) need_arg "$@"; API_PORT=$2; shift ;;
    --storage-root) need_arg "$@"; STORAGE_ROOT=$2; shift ;;
    --env) need_arg "$@"; MAM_ENV_OPT=$2; shift ;;
    --ffmpeg-max) need_arg "$@"; FFMPEG_MAX=$2; shift ;;
    --ingest-bind) need_arg "$@"; INGEST_BIND_OPT=$2; shift ;;
    --ingest-ports) need_arg "$@"; INGEST_PORTS=$2; shift ;;
    --public-host) need_arg "$@"; PUBLIC_HOST=$2; shift ;;
    --with-logs) WITH_LOGS=1 ;;
    --with-monitoring) WITH_MON=1; WITH_LOGS=1 ;;
    --no-build) BUILD=0 ;;
    --no-start) START=0 ;;
    -y|--yes) YES=1 ;;
    --check) CHECK_ONLY=1 ;;
    -h|--help) sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "option inconnue : $1 (scripts/install.sh --help)" ;;
  esac
  shift
done

# Validation des valeurs fournies (jamais interprétées par le shell, écrites telles quelles dans .env).
is_ip() { [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] && for o in ${1//./ }; do [ "$o" -le 255 ] || return 1; done; }
is_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
[ -z "$API_BIND" ] || is_ip "$API_BIND" || die "--api-bind : adresse IPv4 attendue (ex. 0.0.0.0 ou 127.0.0.1)"
[ -z "$API_PORT" ] || is_port "$API_PORT" || die "--api-port : port 1-65535 attendu"
[ -z "$INGEST_BIND_OPT" ] || is_ip "$INGEST_BIND_OPT" || die "--ingest-bind : adresse IPv4 attendue"
if [ -n "$INGEST_PORTS" ]; then
  [[ "$INGEST_PORTS" =~ ^([0-9]+)-([0-9]+)$ ]] || die "--ingest-ports : format MIN-MAX attendu (ex. 9000-9003)"
  IP_MIN=${BASH_REMATCH[1]} IP_MAX=${BASH_REMATCH[2]}
  is_port "$IP_MIN" && is_port "$IP_MAX" && [ "$IP_MIN" -le "$IP_MAX" ] && [ $((IP_MAX - IP_MIN)) -lt 64 ] \
    || die "--ingest-ports : plage invalide (1-65535, MIN ≤ MAX, 64 ports au plus)"
fi
[ -z "$FFMPEG_MAX" ] || { [[ "$FFMPEG_MAX" =~ ^[1-8]$ ]] || die "--ffmpeg-max : 1 à 8 (limite absolue : 8 conteneurs)"; }
[ -z "$MAM_ENV_OPT" ] || [[ "$MAM_ENV_OPT" =~ ^[a-z][a-z0-9-]{0,30}$ ]] || die "--env : nom simple attendu (ex. production)"
[ -z "$STORAGE_ROOT" ] || [[ "$STORAGE_ROOT" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "--storage-root : chemin absolu sans espace ni caractère spécial"
[ -z "$PUBLIC_HOST" ] || [[ "$PUBLIC_HOST" =~ ^[A-Za-z0-9.-]{1,253}$ ]] || die "--public-host : IP ou nom d'hôte attendu"

confirm() {  # confirm "question" → 0 si oui
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || die "$1 — relancer avec --yes pour une exécution non interactive"
  local r; read -r -p "  ?     $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]
}

# --- .env : lecture et écriture sans l'interpréter (valeurs avec espaces, ex. ES_JAVA_OPTS) ------------------
ENV_FILE=.env
env_get() { [ -f "$ENV_FILE" ] || return 0; grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2- || true; }
env_has() { [ -f "$ENV_FILE" ] && grep -q "^$1=" "$ENV_FILE"; }
env_set() {  # remplace ou ajoute KEY=VALUE (valeur validée en amont, sans retour à la ligne)
  local k=$1 v=$2 tmp
  tmp=$(mktemp "$ROOT/.env.XXXXXX"); chmod 600 "$tmp"
  if grep -q "^$k=" "$ENV_FILE"; then
    awk -v k="$k" -v v="$v" 'BEGIN{FS=OFS="="} $1==k && !d {print k "=" v; d=1; next} {print}' "$ENV_FILE" >"$tmp"
  else
    cat "$ENV_FILE" >"$tmp"; printf '%s=%s\n' "$k" "$v" >>"$tmp"
  fi
  mv "$tmp" "$ENV_FILE"
}
rand_secret() { openssl rand -hex 24; }

# =========================================================================================================
step "Prérequis"
[ "$(uname -s)" = Linux ] || die "Linux requis (montages SMB/NFS, propagation des montages)."
[ -f docker-compose.yml ] && [ -f .env.example ] && [ -f Dockerfile ] || die "lancer depuis une copie complète du dépôt (docker-compose.yml, .env.example)."
for c in docker openssl curl awk; do command -v "$c" >/dev/null || die "commande « $c » absente (voir docs/installation.md, « Prérequis »)."; done
ok "Linux, docker, openssl, curl"

docker info >/dev/null 2>&1 || die "Docker ne répond pas : démon arrêté, ou utilisateur $(id -un) hors du groupe « docker » (sudo usermod -aG docker $(id -un), puis se reconnecter)."
DV=$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo 0)
[ "${DV%%.*}" -ge 26 ] 2>/dev/null || die "Docker Engine ≥ 26 requis : montage d'un sous-dossier de volume dans les conteneurs FFmpeg (trouvé : $DV)."
ok "Docker Engine $DV"
CV=$(docker compose version --short 2>/dev/null || true)
[ -n "$CV" ] || die "Docker Compose v2 absent (paquet docker-compose-plugin)."
ver_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }
ver_ge "${CV#v}" 2.24.4 || die "Docker Compose ≥ 2.24.4 requis (balise !override de l'override des ports ; trouvé : $CV)."
ok "Docker Compose $CV"

SOCK=${MAM_INSTALL_DOCKER_SOCK:-/var/run/docker.sock}   # variable réservée aux tests du script
SOCK_GID=$(stat -c %g "$SOCK" 2>/dev/null || true)
[ -n "$SOCK_GID" ] || die "$SOCK introuvable : le lanceur FFmpeg en a besoin."
ok "socket Docker (groupe $SOCK_GID)"

CPUS=$(nproc); MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
MIN_MEM=6000; [ "$WITH_LOGS" = 1 ] && MIN_MEM=7000; [ "$WITH_MON" = 1 ] && MIN_MEM=7500
[ "$CPUS" -ge 4 ] && ok "$CPUS CPU" || warn "$CPUS CPU : 4 au minimum conseillés (transcodages lents ou en attente)."
[ "$MEM_MB" -ge "$MIN_MEM" ] && ok "$MEM_MB Mo de mémoire" || warn "$MEM_MB Mo de mémoire : environ $MIN_MEM Mo conseillés pour cette configuration."
DOCKER_ROOT=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || echo /var/lib/docker)
FREE_GB=$(df -P -BG "$DOCKER_ROOT" 2>/dev/null | awk 'NR==2 {gsub("G","",$4); print $4}')
USE_PCT=$(df -P "$DOCKER_ROOT" 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}')
if [ "${FREE_GB:-0}" -lt 15 ]; then warn "${FREE_GB:-?} Go libres sous $DOCKER_ROOT : 15 Go au moins pour les images, plus les médias (MinIO)."
else ok "${FREE_GB} Go libres sous $DOCKER_ROOT"; fi
[ "${USE_PCT:-0}" -lt 85 ] || warn "disque Docker rempli à ${USE_PCT} % : Elasticsearch refuse d'allouer de nouveaux index à 90 % et passe en lecture seule à 95 %."

for m in cifs nfs; do
  if grep -qw "$m" /proc/filesystems || modinfo "$m" >/dev/null 2>&1; then ok "module noyau $m disponible"
  else warn "module noyau $m introuvable : stockages $( [ $m = cifs ] && echo SMB || echo NFS ) impossibles (paquet linux-modules-extra sur Ubuntu)."; fi
done

# Ports : libres, ou déjà tenus par cette pile (réexécution).
port_busy() { ss -Hltn "sport = :$1" 2>/dev/null | grep -q .; }
OWN=$(docker compose ps -q 2>/dev/null | wc -l || echo 0)
P=${API_PORT:-$(env_get MAM_API_PORT)}; P=${P:-8000}
if command -v ss >/dev/null && port_busy "$P" && [ "$OWN" -eq 0 ]; then die "port $P déjà utilisé par un autre programme : choisir --api-port."; fi
ok "port de l'interface : $P"

if [ "$CHECK_ONLY" = 1 ]; then
  printf '\nPrérequis vérifiés (%d avertissement(s)). Aucune modification faite.\n' "${#WARNINGS[@]}"; exit 0
fi

# =========================================================================================================
step "Configuration (.env, secrets)"
# Nom de projet fixe : les volumes mam_ingestwork / mam-ffmpeg-work et l'image mam-transcoder en dépendent.
VOLS_EXIST=0; docker volume inspect mam_pgdata >/dev/null 2>&1 && VOLS_EXIST=1
if [ ! -f "$ENV_FILE" ]; then
  [ "$VOLS_EXIST" -eq 0 ] || die "le volume mam_pgdata existe mais .env est absent : les mots de passe de la base sont inconnus.
       Restaurer le .env d'origine (sauvegarde), ou — après sauvegarde, perte de données — supprimer les volumes mam_*."
  umask 077
  cp .env.example "$ENV_FILE"; chmod 600 "$ENV_FILE"
  # Chaque valeur « change-me… » reçoit un secret aléatoire distinct ; jamais affiché ni passé en argument.
  n=0
  for k in $(grep -E '^[A-Z0-9_]+=change-me' "$ENV_FILE" | cut -d= -f1); do
    [ "$k" = KIBANA_ENCRYPTION_KEY ] && v="$(rand_secret)$(rand_secret)" || v=$(rand_secret)
    env_set "$k" "$v"; n=$((n + 1))
  done
  env_set DATABASE_URL "postgresql+psycopg://$(env_get POSTGRES_USER):$(env_get POSTGRES_PASSWORD)@postgres:5432/$(env_get POSTGRES_DB)"
  ok ".env créé depuis .env.example (droits 600), $n secrets aléatoires générés"
  NEW_ENV=1
else
  chmod 600 "$ENV_FILE"
  added=0
  while IFS= read -r line; do  # variables apparues dans .env.example depuis l'installation
    k=${line%%=*}; grep -q "^$k=" "$ENV_FILE" && continue
    v=${line#*=}; [[ "$v" == change-me* ]] && v=$(rand_secret)
    printf '%s=%s\n' "$k" "$v" >>"$ENV_FILE"; added=$((added + 1))
  done < <(grep -E '^[A-Z0-9_]+=' .env.example)
  ok ".env existant conservé ($added variable(s) nouvelle(s) ajoutée(s))"
  NEW_ENV=0
  PH=$(grep -cE '^[A-Z0-9_]+=change-me' "$ENV_FILE" || true)
  [ "$PH" -eq 0 ] || warn "$PH valeur(s) « change-me » dans .env : secrets de démonstration. Les changer demande une rotation (docs/installation.md, « Secrets »)."
fi

detect_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1; }
HOST_IP=$(detect_ip); HOST_IP=${HOST_IP:-127.0.0.1}

# Réglages : option fournie > valeur déjà en place (même vide) > défaut d'installation.
set_opt() { local k=$1 opt=$2 def=$3
  if [ -n "$opt" ]; then env_set "$k" "$opt"
  elif [ "$NEW_ENV" = 1 ] || ! env_has "$k"; then env_set "$k" "$def"; fi; }
set_opt COMPOSE_PROJECT_NAME "" mam
[ "$(env_get COMPOSE_PROJECT_NAME)" = mam ] || die "COMPOSE_PROJECT_NAME doit valoir « mam » (noms de volumes et d'image fixes)."
set_opt MAM_API_BIND "$API_BIND" 0.0.0.0
set_opt MAM_API_PORT "$API_PORT" 8000
set_opt STORAGE_HOST_ROOT "$STORAGE_ROOT" /srv/mam/storages
set_opt MAM_ENV "$MAM_ENV_OPT" production
set_opt FFMPEG_MAX_CONTAINERS "$FFMPEG_MAX" 2
set_opt INGEST_BIND "$INGEST_BIND_OPT" 127.0.0.1
[ -z "$INGEST_PORTS" ] || { env_set INGEST_PORT_MIN "$IP_MIN"; env_set INGEST_PORT_MAX "$IP_MAX"; }
set_opt INGEST_PUBLIC_HOST "$PUBLIC_HOST" "$HOST_IP"
env_set DOCKER_GID "$SOCK_GID"
# Production : documentation interactive de l'API retirée par défaut (réactivable dans .env).
[ "$NEW_ENV" = 1 ] && [ "$(env_get MAM_ENV)" = production ] && env_set API_DOCS_ENABLED false
FILES=docker-compose.yml
[ "$WITH_LOGS" = 1 ] || [[ "$(env_get COMPOSE_FILE)" == *docker-compose.logs.yml* ]] && { WITH_LOGS=1; FILES+=:docker-compose.logs.yml; }
[ "$WITH_MON" = 1 ] || [[ "$(env_get COMPOSE_FILE)" == *docker-compose.monitoring.yml* ]] && { WITH_MON=1; FILES+=:docker-compose.monitoring.yml; }
FILES+=:docker-compose.override.yml
env_set COMPOSE_FILE "$FILES"
[ "$WITH_LOGS" = 1 ] && set_opt KIBANA_PUBLIC_URL "" "http://$HOST_IP:5601"
ok "projet mam ; interface sur $(env_get MAM_API_BIND):$(env_get MAM_API_PORT) ; environnement $(env_get MAM_ENV) ; FFmpeg ≤ $(env_get FFMPEG_MAX_CONTAINERS) conteneurs"
ok "fichiers Compose : $FILES"

# =========================================================================================================
step "Ports publiés (docker-compose.override.yml)"
MARK="# Généré par scripts/install.sh"
if [ -f docker-compose.override.yml ] && ! grep -q "^$MARK" docker-compose.override.yml; then
  ok "override écrit à la main conservé tel quel (vérifier qu'il publie l'api ; les autres ports restent locaux par défaut)"
  [ "$WITH_LOGS" = 1 ] || [ "$WITH_MON" = 1 ] && info "les services kibana / grafana doivent exister dans COMPOSE_FILE si l'override les mentionne"
else
  {
    echo "$MARK — régénéré à chaque exécution ; pour le personnaliser, retirer cette première ligne."
    echo "# Interface et API sur le réseau (http://IP:PORT, sans TLS : ne pas rediriger vers Internet)."
    echo "# Consoles d'administration et données : boucle locale uniquement (accès : tunnel SSH ou poste local)."
    echo "services:"
    echo "  api:"
    echo "    ports: !override [\"\${MAM_API_BIND:-0.0.0.0}:\${MAM_API_PORT:-8000}:8000\"]"
    echo "  minio:"
    echo "    ports: !override [\"127.0.0.1:9001:9001\"]"
    [ "$WITH_LOGS" = 1 ] && { echo "  kibana:"; echo "    ports: !override [\"127.0.0.1:5601:5601\"]"; }
    [ "$WITH_MON" = 1 ] && { echo "  grafana:"; echo "    ports: !override [\"127.0.0.1:3000:3000\"]"; }
    true
  } >docker-compose.override.yml
  ok "override écrit : api publiée, console MinIO$( [ "$WITH_LOGS" = 1 ] && echo ', Kibana')$( [ "$WITH_MON" = 1 ] && echo ', Grafana') sur 127.0.0.1"
fi
docker compose config -q || die "configuration Compose invalide (docker compose config)."
ok "configuration Compose valide"

# =========================================================================================================
step "Dossier des stockages SMB/NFS"
SR=$(env_get STORAGE_HOST_ROOT)
case "$SR" in /*) ;; *) SR="$ROOT/${SR#./}" ;; esac
if [ ! -d "$SR" ]; then
  if mkdir -p "$SR" 2>/dev/null; then ok "créé : $SR"
  elif command -v sudo >/dev/null && confirm "créer $SR avec sudo ?"; then sudo mkdir -p "$SR"; ok "créé (sudo) : $SR"
  else die "impossible de créer $SR (droits) : le créer à la main ou choisir --storage-root."; fi
else ok "existe : $SR"; fi
# rshared exige que le point de montage contenant soit partagé (systemd : oui par défaut).
PROP=$(findmnt -n -o PROPAGATION -T "$SR" 2>/dev/null || echo inconnu)
if [[ "$PROP" == shared* ]]; then ok "propagation des montages : $PROP"
else warn "propagation « $PROP » sur $SR : storage-mounter demande un montage partagé. Corriger : sudo mount --make-rshared \"$(findmnt -n -o TARGET -T "$SR")\" (à rendre permanent, docs/installation.md)."; fi
MANUAL+=("Stockages SMB/NFS : à déclarer dans l'interface (menu Stockage) ; identifiants SMB saisis là, jamais dans un fichier.")

[ "$START" = 1 ] || { printf '\nConfiguration prête (--no-start) : docker compose up -d pour démarrer.\n'; exit 0; }

# =========================================================================================================
if [ "$BUILD" = 1 ]; then
  step "Construction des images (premier passage : 10 à 20 min, compilation de bmx incluse)"
  docker compose build --pull || die "construction échouée (voir la sortie ci-dessus ; espace disque : df -h $DOCKER_ROOT)."
  docker image inspect mam-transcoder:latest >/dev/null 2>&1 || die "image mam-transcoder:latest absente après construction (image des jobs FFmpeg)."
  ok "images construites (mam-api, mam-indexer, mam-transcoder, mam-storage-mounter…)"
  docker builder prune -f >/dev/null 2>&1 && info "cache de construction inutilisé libéré"
fi

# =========================================================================================================
step "Démarrage (migrations de la base appliquées par l'api)"
wait_healthy() {  # wait_healthy SERVICE SECONDES
  local s=$1 t=$2 i st
  for ((i = 0; i < t; i += 3)); do
    st=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
         "$(docker compose ps -q "$s" 2>/dev/null | head -n1)" 2>/dev/null || echo absent)
    [ "$st" = healthy ] && return 0
    sleep 3
  done
  return 1
}
if [ "$WITH_LOGS" = 1 ]; then
  # Comptes Elasticsearch des logs avant Kibana/Filebeat (sinon ils échouent à l'authentification).
  docker compose up -d elasticsearch >/dev/null
  wait_healthy elasticsearch 300 || die "Elasticsearch ne devient pas sain (docker compose logs elasticsearch)."
  scripts/logs-setup.sh >/dev/null && ok "logs : comptes, rôles et rétention Elasticsearch (scripts/logs-setup.sh)" \
    || die "scripts/logs-setup.sh a échoué (relancer à la main pour le détail)."
fi
if [ "$WITH_MON" = 1 ]; then
  docker compose up -d postgres >/dev/null; wait_healthy postgres 120 || die "PostgreSQL ne devient pas sain."
  docker compose --profile setup run --rm observability-setup >/dev/null \
    && ok "supervision : comptes de lecture Elasticsearch / PostgreSQL" || die "observability-setup a échoué (docker compose --profile setup run --rm observability-setup)."
fi
docker compose up -d --quiet-pull || die "démarrage incomplet (docker compose ps ; docker compose logs)." 
wait_healthy api 300 || die "l'api ne devient pas saine : docker compose logs api (migrations, base, MinIO)."
ok "api saine"
for s in storage-mounter ffmpeg-launcher; do wait_healthy "$s" 180 && ok "$s sain" || warn "$s pas encore sain (docker compose logs $s)."; done
if [ "$WITH_LOGS" = 1 ]; then
  wait_healthy kibana 300 && scripts/logs-setup.sh --dashboard >/dev/null && ok "Kibana : tableau de bord « Theia — logs » importé" \
    || warn "tableau de bord Kibana non importé : relancer scripts/logs-setup.sh --dashboard quand Kibana répond."
fi

# =========================================================================================================
step "Vérification"
PORT=$(env_get MAM_API_PORT); BASE="http://127.0.0.1:$PORT"
[ "$(env_get MAM_API_BIND)" = 0.0.0.0 ] || [ "$(env_get MAM_API_BIND)" = 127.0.0.1 ] || BASE="http://$(env_get MAM_API_BIND):$PORT"
curl -fsS "$BASE/health" >/dev/null && ok "/health" || die "/health ne répond pas sur $BASE."
READY=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/ready")
[ "$READY" = 200 ] && ok "/ready (base, Redis, stockage objet)" || warn "/ready répond $READY (curl $BASE/ready pour le détail)."
NOTRUN=$(docker compose ps --format '{{.Service}} {{.State}}' | awk '$2 != "running" {print $1}' | tr '\n' ' ')
[ -z "$NOTRUN" ] && ok "tous les services tournent" || warn "services arrêtés : $NOTRUN"
SETUP=$(curl -fsS "$BASE/setup/status" 2>/dev/null || echo '{}')

# =========================================================================================================
PUB=$(env_get MAM_API_BIND); [ "$PUB" = 0.0.0.0 ] && PUB=$HOST_IP
printf '\n\033[1mTheia est installé.\033[0m  Interface : http://%s:%s/\n' "$PUB" "$PORT"
if [[ "$SETUP" == *'"needs_setup":true'* ]]; then
  printf '  → Premier démarrage : ouvrir http://%s:%s/#/setup pour créer le compte administrateur.\n' "$PUB" "$PORT"
  printf "    (page disponible uniquement tant qu'aucun administrateur n'existe ; aucun mot de passe par défaut)\n"
fi
printf '\nÀ faire à la main :\n'
[ "$(env_get MAM_API_BIND)" = 0.0.0.0 ] && MANUAL+=("Pare-feu : autoriser $PORT/tcp depuis le réseau local seulement (non fait par le script). Pas de TLS : ne pas exposer à Internet.")
[ "$(env_get INGEST_BIND)" = 0.0.0.0 ] && MANUAL+=("Ingest SRT : ouvrir $(env_get INGEST_PORT_MIN)-$(env_get INGEST_PORT_MAX)/udp au pare-feu pour les émetteurs.")
MANUAL+=("Sauvegardes : planifier scripts/backup.sh (cron) et copier ~/mam-backups hors du serveur.")
MANUAL+=("Copier .env en lieu sûr (gestionnaire de secrets) : sans lui, la base et les médias sont inaccessibles.")
[ "$WITH_LOGS" = 1 ] && MANUAL+=("Kibana : http://127.0.0.1:5601 (compte $(env_get KIBANA_USER), mot de passe KIBANA_USER_PASSWORD de .env).")
[ "$WITH_MON" = 1 ] && MANUAL+=("Grafana : http://127.0.0.1:3000 (compte admin, mot de passe GRAFANA_ADMIN_PASSWORD de .env).")
for m in "${MANUAL[@]}"; do printf '  - %s\n' "$m"; done
if [ "${#WARNINGS[@]}" -gt 0 ]; then printf '\nAvertissements :\n'; for w in "${WARNINGS[@]}"; do printf '  - %s\n' "$w"; done; fi
