# shellcheck shell=bash
# scripts/install.sh — composants retenus et prérequis du serveur.
# Chargé par scripts/install.sh, jamais lancé seul.

# Composants : option > choix mémorisé dans .env > défaut (activé). Supervision sans logs : non proposée (Grafana
# affiche les logs de Loki dans ses tableaux de bord, ses liens et ses alertes).
choice() { local opt=$1 key=$2 def=$3 v; v=${opt:-$(env_get "$key")}
  [ -n "$v" ] || v=$(grep -h "^$key=" deploy/swarm/local.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)   # Swarm
  printf '%s' "${v:-$def}"; }
WITH_LOGS=$(choice "$OPT_LOGS" MAM_INSTALL_LOGS 1)
WITH_MON=$(choice "$OPT_MON" MAM_INSTALL_MONITORING 1)
WITH_SWAGGER=$(choice "$OPT_SWAGGER" MAM_INSTALL_SWAGGER 1)
GPU_MODE=$(choice "$OPT_GPU" MAM_INSTALL_GPU auto)
for v in WITH_LOGS WITH_MON WITH_SWAGGER; do [[ "${!v}" =~ ^[01]$ ]] || die "valeur MAM_INSTALL_* invalide dans .env pour $v : 0 ou 1 attendu."; done
[[ "$GPU_MODE" =~ ^(auto|off)$ ]] || die "MAM_INSTALL_GPU invalide dans .env : auto ou off attendu."
[ "$WITH_MON" = 1 ] && [ "$WITH_LOGS" = 0 ] && { [ "$OPT_MON" = 1 ] && WITH_LOGS=1 || WITH_MON=0; }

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
# Après un reboot, les services (restart: unless-stopped) ne repartent que si le démon Docker démarre au boot.
SYSTEMCTL=${MAM_INSTALL_SYSTEMCTL:-systemctl}   # variable réservée aux tests du script
if command -v "$SYSTEMCTL" >/dev/null && [ -d /run/systemd/system ] || [ -n "${MAM_INSTALL_SYSTEMCTL:-}" ]; then
  if [ "$("$SYSTEMCTL" is-enabled docker 2>/dev/null)" = enabled ]; then ok "Docker démarré au boot (Theia repart après un redémarrage du serveur)"
  else warn "Docker n'est pas activé au démarrage : Theia ne repartira pas après un redémarrage du serveur (sudo systemctl enable docker)."
       MANUAL+=("Démarrage automatique : « sudo systemctl enable docker » pour que Theia reparte après un redémarrage du serveur (docs/configuration.md, « Redémarrage du serveur »)."); fi
fi
CV=$(docker compose version --short 2>/dev/null || true)
[ -n "$CV" ] || die "Docker Compose v2 absent (paquet docker-compose-plugin)."
ver_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" = "$2" ]; }
ver_ge "${CV#v}" 2.24.4 || die "Docker Compose ≥ 2.24.4 requis (balise !override de l'override des ports ; trouvé : $CV)."
ok "Docker Compose $CV"

SOCK=${MAM_INSTALL_DOCKER_SOCK:-/var/run/docker.sock}   # variable réservée aux tests du script
SOCK_GID=$(stat -c %g "$SOCK" 2>/dev/null || true)
[ -n "$SOCK_GID" ] || die "$SOCK introuvable : le lanceur FFmpeg en a besoin."
ok "socket Docker (groupe $SOCK_GID)"

CPUS=${MAM_INSTALL_NPROC:-$(nproc)}; MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
MIN_MEM=6000; [ "$WITH_LOGS" = 1 ] && MIN_MEM=6500; [ "$WITH_MON" = 1 ] && MIN_MEM=7000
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
