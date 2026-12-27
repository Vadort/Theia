#!/usr/bin/env bash
# Exploitation de Theia sur Docker Swarm (pile « mam »). Procédure complète : docs/deployment.md.
#
#   scripts/swarm.sh label NŒUD [data] [app] [media] [ingest]   étiquettes de placement (mam.data / mam.app /
#                                                mam.media : FFmpeg, plusieurs nœuds possibles / mam.ingest : un nœud media)
#   scripts/swarm.sh unlabel NŒUD [data] [app] [media] retire des étiquettes de placement
#   scripts/swarm.sh build [TAG]                   images runtime / media / mounter, et media-mxl si MXL_DOMAIN (+ push
#                                                  si MAM_REGISTRY, sinon copie par SSH vers le worker de MAM_WORKERS)
#   scripts/swarm.sh secrets [--from-env FICHIER]  secrets Swarm manquants (aléatoires, ou repris d'un .env Compose)
#   scripts/swarm.sh tls CERT.pem CLE.pem          certificat HTTPS de production (secrets mam_tls_cert / mam_tls_key ;
#                                                  nouveau nom si déjà présents, retenu dans prod.override.env)
#   scripts/swarm.sh tls --self-signed             certificat signé par une autorité locale (secrets/tls/ca.pem, à
#                                                  importer dans les navigateurs) pour MAM_HOST et GRAFANA_HOST.
#                                                  Automatique au « deploy prod » sans certificat, puis renouvelé s'il
#                                                  expire sous 30 jours ou ne couvre plus ces noms
#   scripts/swarm.sh dashboard-password [--user NOM] [--password-file FICHIER | --keep]
#                                                  production : identifiants du tableau de bord Traefik
#                                                  (https://traefik.MAM_HOST) ; mot de passe aléatoire, lu dans
#                                                  FICHIER (1re ligne), ou --keep : celui de
#                                                  secrets/traefik_dashboard_password ; appliqués au deploy prod
#   scripts/swarm.sh deploy local|prod [--no-logs] [--no-monitoring]
#   scripts/swarm.sh mounter                       storage-mounter principal (Compose) sur ce nœud (manager, nœud app)
#   scripts/swarm.sh join USER@HÔTE                rattache un worker au cluster (SSH par clé), étiquette media
#   scripts/swarm.sh push-images USER@HÔTE         copie les images sur le worker (docker save | ssh docker load)
#   scripts/swarm.sh clean [--apply]               anciennes images de Theia, sur ce nœud et les workers : les liste, ou les
#                                                  supprime ; gardées : version en service et version précédente
#   scripts/swarm.sh worker-mounter USER@HÔTE      storage-mounter secondaire sur le worker (par SSH)
#   scripts/swarm.sh migrate | setup               jobs ponctuels (migrations, comptes de supervision ES/PG)
#   scripts/swarm.sh reindex [--repair]            index de recherche : reconstruction, ou réparation (cron nocturne)
#   scripts/swarm.sh status | verify [URL…]       état des services ; contrôles (santé, réplicas, conteneurs FFmpeg)
#   scripts/swarm.sh setup-code                    code d'installation de la page /setup (sur un nœud qui exécute mam_api)
#   scripts/swarm.sh backup [--with-media]         = scripts/backup.sh (à lancer sur le nœud data)
#   scripts/swarm.sh restore --list | [--test] FICHIER   = scripts/restore.sh (serveur de la base principale)
#   scripts/swarm.sh db-status                     PostgreSQL : base principale, réplique du worker, retard
#   scripts/swarm.sh db-switchover                 échange les rôles sans perte (ex. retour sur le manager après une panne)
#   scripts/swarm.sh db-promote                    machine de la base principale perdue : la réplique devient principale
#   scripts/swarm.sh rm                            retire la pile (volumes et secrets conservés)
#   scripts/swarm.sh stop-cluster [--yes]          arrête Theia et défait le cluster ; données gardées, secrets
#                                                  enregistrés avant dans secrets/cluster (à copier en lieu sûr)
#   scripts/swarm.sh start-cluster [--advertise-addr IP]   recrée le cluster défait par stop-cluster et relance Theia
#
# Variables de déploiement : deploy/swarm/local.env ou deploy/swarm/production.env (non secrètes), complétées par
# deploy/swarm/local.override.env (réglages du cluster écrits par scripts/install.sh --swarm, pour les deux
# environnements) puis, en production, deploy/swarm/prod.override.env (certificat, sous-réseau : écrit par ce script) ;
# réglages de l'application : deploy/swarm/mam.env ; TAG des images : MAM_TAG (défaut : commit git court).
# Aucun secret n'est affiché ni passé en argument de commande (entrée standard de `docker secret create`, de ssh).
# Ingest MXL : MXL_DOMAIN=CHEMIN (domaine de l'hôte, ex. /dev/shm/mxl) dans deploy/swarm/<env>.override.env ajoute
# stack.mxl.yml (ingest MXL sur le nœud « ingest », domaine créé sur ce nœud ; api : catalogue publié par l'ingest).
# Aspera (brique « Livrer ») : ASPERA_DIR=CHEMIN (dossier du client IBM Aspera, installé sur chaque worker) au même endroit ajoute
# stack.aspera.yml.
# Worker (deux nœuds) : MAM_WORKERS=USER@HÔTE dans deploy/swarm/<env>.override.env (écrit par scripts/install.sh
# --swarm --worker) ; accès SSH par clé (BatchMode), Docker utilisable par cet utilisateur sur le worker.
set -euo pipefail
cd "$(dirname "$0")/.."

STACK=mam
SWARM_DIR=deploy/swarm
NODE_SECRETS=${MAM_NODE_SECRETS:-/etc/mam/secrets}
TLS_DIR=${MAM_TLS_DIR:-secrets/tls}   # autorité et certificat auto-signés (jamais versionnés : secrets/ ignoré par git)
log() { printf '%s swarm %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERREUR $*" >&2; exit 1; }
# shellcheck source=lib/diagnose.sh
. scripts/lib/diagnose.sh

# Secrets : nom Swarm → variable d'un .env Compose (reprise lors d'une migration depuis Compose)
SECRETS=(postgres_password:POSTGRES_PASSWORD database_url:DATABASE_URL s3_access_key:S3_ACCESS_KEY
         s3_secret_key:S3_SECRET_KEY es_password:ES_PASSWORD launcher_token:LAUNCHER_TOKEN mounter_token:MOUNTER_TOKEN
         secret_key:MAM_SECRET_KEY
         grafana_admin_password:GRAFANA_ADMIN_PASSWORD
         es_monitor_password:ES_MONITOR_PASSWORD pg_monitor_password:PG_MONITOR_PASSWORD)
NODE_FILE_SECRETS=(database_url mounter_token)   # aussi écrits en fichiers 0600 pour storage-mounter (Compose)
# Jeton commun aux services de montage (identifiants SMB transmis du principal aux workers) : fichier de nœud
# seulement, jamais un secret Swarm (aucun service de la pile, ni l'API, ne le reçoit).
PEER_SECRET=mounter_peer_token
# Ancien service Compose « storage-mounter » (avant le renommage en « mounter ») : même nom de conteneur, retiré avant
# le démarrage du nouveau (Compose ne retire les orphelins qu'après avoir créé les conteneurs).
LEGACY_MOUNTER='docker ps -aq --filter label=com.docker.compose.project=mam --filter label=com.docker.compose.service=storage-mounter | xargs -r docker rm -f >/dev/null'
SSH=${MAM_SSH:-ssh}
# Lancé par sudo : ssh avec le compte appelant (sa clé ~/.ssh et ses known_hosts), pas avec ceux de root.
SSH_AS=(); [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] && [ -z "${MAM_SSH:-}" ] \
  && SSH_AS=(sudo -u "$SUDO_USER" -H --)
# Commande distante exécutée par sh, quel que soit le shell de connexion du compte (fish, zsh…) : encodée en
# base64 (caractères sûrs pour tout shell), décodée et évaluée par sh ; l'entrée standard reste celle de ssh.
rsh() {
  local t=$1; shift; local b; b=$(printf '%s' "$*" | base64 -w0)
  "${SSH_AS[@]}" "$SSH" -o BatchMode=yes -o ConnectTimeout=10 "$t" "sh -c 'eval \"\$(echo $b | base64 -d)\"'"
}
valid_target() { [[ "$1" =~ ^([A-Za-z0-9._-]{1,32}@)?[A-Za-z0-9.-]{1,253}$ ]]; }
valid_node() { [[ "$1" =~ ^[A-Za-z0-9._-]{1,63}$ ]]; }
workers() {   # liste des workers (USER@HÔTE), variable ou fichier de réglages du cluster
  local w=${MAM_WORKERS:-}
  [ -n "$w" ] || w=$(grep -h '^MAM_WORKERS=' "$SWARM_DIR"/*.override.env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true)
  printf '%s\n' $w
}

load_env() {   # $1 : local | prod
  local file
  case "${1:-}" in
    local) file=$SWARM_DIR/local.env ;;
    prod) file=$SWARM_DIR/production.env ;;
    *) die "environnement attendu : local ou prod" ;;
  esac
  [ -f "$file" ] || die "$file absent (copier $file.example)"
  [ -f "$SWARM_DIR/mam.env" ] || die "$SWARM_DIR/mam.env absent (copier mam.env.example)"
  # Réglages de l'application (mam.env, écrits par scripts/install.sh --set ou ses questions) : aussi disponibles pour
  # les fichiers de pile (ex. LOGS_RETENTION_DAYS, AUDIT_RETENTION_DAYS pour Loki). Lignes CLÉ=valeur simples
  # seulement, jamais interprétées ; local.env / production.env et l'override l'emportent.
  local k v
  while IFS='=' read -r k v; do export "$k=$v"; done \
    < <(grep -E '^[A-Z][A-Z0-9_]*=[A-Za-z0-9._:/@,+%-]*$' "$SWARM_DIR/mam.env" || true)
  set -a; . "$file"; set +a
  # Réglages propres à ce cluster (réplicas, capacité, workers), écrits par scripts/install.sh --swarm dans
  # local.override.env, communs aux deux environnements ; en production, prod.override.env l'emporte (certificat,
  # sous-réseau : écrits par ce script). Non versionnés.
  local o
  for o in local "$1"; do
    if [ -f "$SWARM_DIR/$o.override.env" ]; then set -a; . "$SWARM_DIR/$o.override.env"; set +a; fi
    [ "$1" != local ] || break
  done
  [ "$1" != prod ] || router_rules
  # Places FFmpeg : FFMPEG_MAX_CONTAINERS est partagé entre les workers, les places GPU valent pour chacun.
  FFMPEG_NODES=$(workers | grep -c . || true); [ "$FFMPEG_NODES" -ge 1 ] || FFMPEG_NODES=1; export FFMPEG_NODES
  images
}

valid_ipv4() { [[ "$1" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] \
  && (( 10#${BASH_REMATCH[1]} <= 255 && 10#${BASH_REMATCH[2]} <= 255 && 10#${BASH_REMATCH[3]} <= 255 && 10#${BASH_REMATCH[4]} <= 255 )); }
router_rules() {   # production : règles Traefik (nom, plus adresses IP de MAM_HOST_IPS), nom du tableau de bord
  local ip rule="" iprule=""
  [ -z "${MAM_HOST:-}" ] || rule="Host(\`$MAM_HOST\`)"
  for ip in ${MAM_HOST_IPS:+${MAM_HOST_IPS//,/ }}; do
    valid_ipv4 "$ip" || die "MAM_HOST_IPS : adresse IPv4 invalide « $ip »"
    rule+="${rule:+ || }Host(\`$ip\`)"; iprule+="${iprule:+ || }Host(\`$ip\`)"
  done
  export MAM_ROUTER_RULE=$rule
  # Grafana (:3000) et tableau de bord Traefik (:8443) par adresse IP ; sans IP : routeurs qui ne correspondent à rien.
  export IP_ROUTER_RULE=${iprule:-Host(\`ip-access.invalid\`)}
  # Tableau de bord Traefik : traefik.<MAM_HOST> par défaut.
  [ -n "${TRAEFIK_HOST:-}" ] || TRAEFIK_HOST=${MAM_HOST:+traefik.$MAM_HOST}
  export TRAEFIK_HOST
}

images() {
  MAM_TAG=${MAM_TAG:-$(git rev-parse --short HEAD 2>/dev/null || echo latest)}
  export MAM_TAG
  export MAM_IMAGE_RUNTIME=${MAM_IMAGE_RUNTIME:-${MAM_REGISTRY:-}mam-runtime:$MAM_TAG}
  export MAM_IMAGE_MEDIA=${MAM_IMAGE_MEDIA:-${MAM_REGISTRY:-}mam-media:$MAM_TAG}
  export MAM_IMAGE_MOUNTER=${MAM_IMAGE_MOUNTER:-${MAM_REGISTRY:-}mam-mounter:$MAM_TAG}
  export MAM_IMAGE_MEDIA_MXL=${MAM_IMAGE_MEDIA_MXL:-${MAM_REGISTRY:-}mam-media-mxl:$MAM_TAG}
}

aspera_dir() {   # client IBM Aspera installé par l'administrateur (vide : aucun)
  local d=${ASPERA_DIR:-}
  [ -n "$d" ] || d=$(grep -h '^ASPERA_DIR=' "$SWARM_DIR"/*.override.env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true)
  [ -z "$d" ] || [[ "$d" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "ASPERA_DIR invalide : $d (chemin absolu attendu)"
  printf '%s' "$d"
}

mxl_domain() {   # domaine MXL de l'hôte (vide : MXL désactivé), variable ou fichier de réglages du cluster
  local d=${MXL_DOMAIN:-}
  [ -n "$d" ] || d=$(grep -h '^MXL_DOMAIN=' "$SWARM_DIR"/*.override.env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true)
  [ -z "$d" ] || [[ "$d" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MXL_DOMAIN invalide : $d (chemin absolu attendu)"
  printf '%s' "$d"
}

pg_config_version() {   # à part : un changement de tableau de bord ne doit pas redémarrer PostgreSQL
  MAM_PG_CONFIG_VERSION=$(cat deploy/postgres/ha.sh deploy/postgres/pg_hba.conf 2>/dev/null | sha256sum | cut -c1-10); export MAM_PG_CONFIG_VERSION
}
config_version() {   # empreinte des fichiers montés en configs Swarm (immuables : nouveau nom à chaque changement)
  local extra=()
  for f in "${MAM_RULES_THRESHOLDS:-}" "${MAM_ALERTMANAGER_CONFIG:-}"; do if [ -n "$f" ]; then extra+=("$f"); fi; done
  {
    find deploy/logs deploy/monitoring "$SWARM_DIR/traefik-dynamic.yml" \
         -type f \( -name '*.yml' -o -name '*.json' -o -name '*.alloy' \) -print0 | sort -z | xargs -0 cat
    [ ${#extra[@]} -eq 0 ] || cat "${extra[@]}"
  } | sha256sum | cut -c1-10
}

# --- PostgreSQL : réplique sur un worker (stack.replica.yml, deploy/postgres/ha.sh) ----------------------------------------
replica_wanted() {   # POSTGRES_REPLICA=off (mam.env ou réglages du cluster) : pas de réplique
  local v=${POSTGRES_REPLICA:-}
  [ -n "$v" ] || v=$(grep -h '^POSTGRES_REPLICA=' "$SWARM_DIR/mam.env" "$SWARM_DIR"/*.override.env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true)
  [ "${v:-auto}" != off ]
}
replica_node() { docker node ls --filter node.label=mam.replica=true --format '{{.Hostname}}' 2>/dev/null | head -n1; }
replica_host() {   # nom de la seconde base pour l'application ; vide sans réplique
  if replica_wanted && [ -n "$(replica_node)" ]; then printf 'postgres-replica'; fi
}
db_exec() {   # db_exec postgres|postgres-replica COMMANDE : commande de ha.sh dans le conteneur, sur le nœud où il tourne
  local run="cid=\$(docker ps -q --filter label=com.docker.swarm.service.name=${STACK}_$1 --filter status=running | head -n1); [ -n \"\$cid\" ] || { echo arrêtée; exit 1; }; docker exec \$cid bash /etc/theia/ha.sh $2"
  local w out
  if docker ps -q --filter "label=com.docker.swarm.service.name=${STACK}_$1" --filter status=running 2>/dev/null | grep -q .; then sh -c "$run"; return; fi
  for w in $(workers); do
    out=$(rsh "$w" "$run" 2>/dev/null) || { [ -z "$out" ] || [ "$out" = arrêtée ] || { echo "$out"; return 1; }; continue; }
    echo "$out"; return 0
  done
  echo "arrêtée ou injoignable"; return 1
}
ensure_replica() {   # avant un déploiement : nœud de la réplique choisi une fois (celui de l'ingest), sinon pas de réplique
  local node
  if replica_wanted && [ -z "$(replica_node)" ] && [ -n "$(workers)" ]; then
    node=$(docker node ls --filter node.label=mam.ingest=true --format '{{.Hostname}}' 2>/dev/null | head -n1)
    if [ -n "$node" ] && valid_node "$node" \
       && ! docker node ls --filter node.label=mam.data=true --format '{{.Hostname}}' 2>/dev/null | grep -qx "$node"; then
      docker node update --label-add mam.replica=true "$node" >/dev/null
      log "réplique de PostgreSQL : placée sur $node (étiquette mam.replica ; POSTGRES_REPLICA=off pour s'en passer)"
    fi
  fi
  DB_REPLICA_HOST=$(replica_host); export DB_REPLICA_HOST
  # Réplique retirée alors qu'elle est devenue la base principale : ses données seraient abandonnées.
  if [ -z "$DB_REPLICA_HOST" ] && docker service inspect "${STACK}_postgres-replica" >/dev/null 2>&1 \
     && [[ "$(db_exec postgres-replica status 2>/dev/null)" == principale* ]]; then
    die "la réplique est la base principale : scripts/swarm.sh db-switchover avant de la retirer"
  fi
}
cmd_db_status() {
  [ -n "$(replica_host)" ] || { log "pas de réplique de PostgreSQL (aucun worker, ou POSTGRES_REPLICA=off)"; return 0; }
  local a b
  a=$(db_exec postgres status) || true; b=$(db_exec postgres-replica status) || true
  log "postgres (manager)         : ${a:-injoignable}"
  log "postgres-replica ($(replica_node)) : ${b:-injoignable}"
  case "$a|$b" in
    principale*streaming*"|réplique streaming"|"réplique streaming|principale"*streaming*) log "OK réplique à jour en continu" ;;
    *) log "KO la réplique ne suit pas la base principale"; return 1 ;;
  esac
}
cmd_db_switchover() {
  [ -n "$(replica_host)" ] || die "pas de réplique de PostgreSQL"
  local from=postgres to=postgres-replica i
  [[ "$(db_exec postgres status)" == principale* ]] || { from=postgres-replica; to=postgres; }
  db_exec "$from" switchover || die "bascule refusée (scripts/swarm.sh db-status)"
  for i in $(seq 60); do
    sleep 2
    if [[ "$(db_exec "$to" status 2>/dev/null)" == principale* ]]; then log "OK $to est la base principale"; return 0; fi
  done
  die "bascule non confirmée : scripts/swarm.sh db-status"
}
cmd_db_promote() {   # la machine de la base principale est perdue : décision humaine, jamais automatique
  local to=postgres-replica
  [[ "$(db_exec postgres status 2>/dev/null)" != réplique* ]] || to=postgres
  log "« $to » va devenir la base principale. Les dernières modifications non recopiées avant la panne seront perdues."
  if [ -t 0 ]; then local r; read -r -p "La machine de l'autre base est-elle bien arrêtée ? [o/N] " r; [[ "$r" =~ ^[oOyY] ]] || die "annulé"
  elif [ "${1:-}" != --yes ]; then die "sans terminal : ajouter --yes"; fi
  db_exec "$to" promote || die "promotion refusée"
  log "OK $to est la base principale ; l'ancienne se remettra seule en réplique à son retour"
}

secret_exists() { docker secret inspect "${STACK}_$1" >/dev/null 2>&1; }

cmd_label() {
  local node=${1:?nœud}; shift
  [ $# -gt 0 ] || die "rôle attendu : data, app, media et/ou ingest"
  for role in "$@"; do
    case "$role" in data|app|media|ingest|replica) docker node update --label-add "mam.$role=true" "$node" >/dev/null ;;
                    *) die "rôle inconnu : $role" ;; esac
    log "OK $node : mam.$role=true"
  done
}

cmd_unlabel() {
  local node=${1:?nœud}; shift
  for role in "$@"; do
    case "$role" in data|app|media|ingest|replica) docker node update --label-rm "mam.$role" "$node" >/dev/null 2>&1 || true ;;
                    *) die "rôle inconnu : $role" ;; esac
    log "OK $node : mam.$role retiré"
  done
}

# --- Worker (deux nœuds : manager data + app, worker media) -----------------------------------------------
cmd_join() {   # rattache le worker au cluster de ce manager ; affiche le nom du nœud sur la dernière ligne
  local target=${1:?USER@HÔTE du worker}
  valid_target "$target" || die "worker invalide : $target (USER@HÔTE ou HÔTE)"
  rsh "$target" true 2>/dev/null || die "SSH vers $target impossible sans mot de passe : ssh-copy-id $target, puis relancer"
  rsh "$target" docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 \
    || die "$target : Docker absent ou inaccessible à cet utilisateur (groupe docker, ou utilisateur root)"
  rsh "$target" docker compose version >/dev/null 2>&1 || die "$target : extension « docker compose » absente"
  local march warch; march=$(uname -m); warch=$(rsh "$target" uname -m)
  [ "$march" = "$warch" ] || die "$target : architecture $warch, manager $march (images différentes : non pris en charge)"
  local addr; addr=$(docker info --format '{{.Swarm.NodeAddr}}')
  [ -n "$addr" ] || die "ce nœud n'est pas manager d'un cluster Swarm actif"
  local state nid; read -r state nid <<< "$(rsh "$target" docker info --format "'{{.Swarm.LocalNodeState}} {{.Swarm.NodeID}}'")"
  if [ "$state" = active ]; then
    docker node inspect "$nid" >/dev/null 2>&1 || die "$target appartient déjà à un AUTRE cluster Swarm (docker swarm leave sur ce worker)"
    log "OK $target déjà membre de ce cluster"
  else
    # Ports du cluster ouverts entre les nœuds (le script ne touche jamais au pare-feu).
    rsh "$target" "timeout 5 bash -c '</dev/tcp/$addr/2377'" 2>/dev/null \
      || die "$target ne joint pas $addr:2377/tcp : ouvrir 2377/tcp, 7946/tcp+udp et 4789/udp entre les nœuds (docs/deployment.md)"
    # Jeton passé par l'entrée standard de ssh (jamais dans la ligne de commande locale), puis renouvelé.
    docker swarm join-token -q worker | rsh "$target" 'read -r t; docker swarm join --token "$t" '"$addr"':2377' >/dev/null \
      || die "$target : docker swarm join en échec"
    docker swarm join-token --rotate -q worker >/dev/null
    nid=$(rsh "$target" docker info --format "'{{.Swarm.NodeID}}'")
    log "OK $target a rejoint le cluster (jeton d'adhésion renouvelé)"
  fi
  local name; name=$(docker node inspect "$nid" --format '{{.Description.Hostname}}')
  valid_node "$name" || die "nom de nœud inattendu : $name"
  cmd_label "$name" media >/dev/null
  log "OK $name : mam.media=true"
  echo "$name"
}

cmd_push_images() {   # copie les images sur le worker (sans registre) ; rien si elles y sont déjà, identiques
  local target=${1:?USER@HÔTE du worker}; shift          # puis images en plus (ingest MXL : media-mxl)
  valid_target "$target" || die "worker invalide : $target"
  images
  local img lid rid
  for img in "$MAM_IMAGE_RUNTIME" "$MAM_IMAGE_MEDIA" "$MAM_IMAGE_MOUNTER" "$@"; do
    lid=$(docker image inspect -f '{{.Id}}' "$img" 2>/dev/null) || die "image $img absente : scripts/swarm.sh build"
    rid=$(rsh "$target" docker image inspect -f "'{{.Id}}'" "$img" 2>/dev/null || true)
    if [ "$lid" = "$rid" ]; then log "OK $img déjà présente sur $target"; continue; fi
    log "copie de $img vers $target…"
    docker save "$img" | gzip -1 | rsh "$target" docker load >/dev/null || die "copie de $img vers $target en échec"
    log "OK $img copiée sur $target"
  done
}

# Dossier des montages SMB/NFS : Swarm refuse de démarrer un service dont la source d'un montage « bind » n'existe pas
# sur son nœud (la pile resterait en attente). Créé avant le déploiement sur ce nœud et sur chaque worker : par
# l'utilisateur s'il le peut, sinon par Docker (conteneur éphémère de l'image du service de montage, déjà présente).
storage_root_ok() {   # $1 : chemin ; $2 : worker (USER@HÔTE) ou vide pour ce nœud
  local root=$1 target=${2:-}
  [[ "$root" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MAM_STORAGE_ROOT invalide : $root"
  local mk="test -d '$root' || mkdir -p '$root' 2>/dev/null"
  local dk="docker run --rm --user 0 --network none --entrypoint mkdir -v /:/host '$MAM_IMAGE_MOUNTER' -p '/host$root' >/dev/null"
  if [ -z "$target" ]; then sh -c "$mk" || sh -c "$dk"
  else rsh "$target" "$mk" || rsh "$target" "$dk"; fi
}

ensure_storage_roots() {
  local root=${MAM_STORAGE_ROOT:-/srv/mam/storages} w
  storage_root_ok "$root" || die "$root impossible à créer sur ce nœud"
  for w in $(workers); do
    storage_root_ok "$root" "$w" || die "$root impossible à créer sur le worker $w"
  done
  log "OK dossier des montages $root présent sur chaque nœud"
}

# Domaine MXL : Swarm refuse une tâche dont la source d'un montage n'existe pas, et /dev/shm est vidé à chaque
# démarrage du serveur. Le dossier est créé maintenant et une règle systemd-tmpfiles le recrée au démarrage, avant
# Docker, au nom de root : sous /dev/shm, un dossier d'un utilisateur ordinaire est effacé par systemd-logind à la
# fin de sa dernière session (RemoveIPC). Par l'utilisateur s'il le peut, sinon par Docker (conteneur éphémère).
run_on() {   # $1 : worker (USER@HÔTE) ou vide pour ce nœud ; puis commande (sh)
  local target=$1; shift
  if [ -z "$target" ]; then sh -c "$*"; else rsh "$target" "$*"; fi
}

# Sauvegardes locales de la base (service db-backup) : dossier du nœud data, réservé à l'utilisateur 10001 des conteneurs.
ensure_backup_root() {
  local root=${DB_BACKUP_HOST_ROOT:-/srv/DB_PGSQL} target where
  [[ "$root" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] && [[ "$root" != *..* ]] && [ -n "${root//\//}" ] || die "DB_BACKUP_HOST_ROOT invalide : $root"
  target=$(label_target data "sauvegardes locales") || exit 1
  where=${target:-ce nœud}
  run_on "$target" "docker run --rm --user 0 --network none --entrypoint install -v /:/host '$MAM_IMAGE_MOUNTER' \
    -d -o 10001 -g 10001 -m 700 '/host$root' '/host$root/BACKUP'" || die "$root impossible à créer sur $where"
  log "OK sauvegardes locales de la base : $root/BACKUP sur $where"
}

ingest_target() { label_target ingest "domaine MXL"; }

label_target() {   # $1 : étiquette mam.X, $2 : usage ; nœud qui la porte : vide pour ce nœud, sinon USER@HÔTE du worker
  local node self w
  node=$(docker node ls --filter "node.label=mam.$1=true" --format '{{.Hostname}}' 2>/dev/null | head -n1)
  self=$(docker node inspect self --format '{{.Description.Hostname}}' 2>/dev/null || true)
  if [ -z "$node" ] || [ "$node" = "$self" ]; then return 0; fi
  for w in $(workers); do
    if [ "$(rsh "$w" "docker info --format '{{.Name}}'" 2>/dev/null)" = "$node" ]; then echo "$w"; return 0; fi
  done
  die "$2 : nœud mam.$1 « $node » absent de MAM_WORKERS (accès SSH nécessaire pour y créer un dossier)"
}

ensure_mxl_domain() {   # $1 : domaine ; sur le nœud de l'ingest (ce nœud ou un worker, par SSH)
  local dom=$1 dir=${MAM_TMPFILES_DIR:-/etc/tmpfiles.d} target
  target=$(ingest_target) || exit 1
  local rule="d $dom 0755 root root -" where=${target:-ce nœud}
  local mk="test -d '$dom' || mkdir -p '$dom' 2>/dev/null"
  local dk="docker run --rm --user 0 --network none --entrypoint mkdir -v /:/host '$MAM_IMAGE_MOUNTER' -p '/host$dom' >/dev/null"
  local rk="test \"\$(cat '$dir/mam-mxl.conf' 2>/dev/null)\" = '$rule' || printf '%s\\n' '$rule' 2>/dev/null > '$dir/mam-mxl.conf' \
    || printf '%s\\n' '$rule' | docker run --rm -i --user 0 --network none --entrypoint sh -v '$dir:/t' '$MAM_IMAGE_MOUNTER' -c 'cat > /t/mam-mxl.conf'"
  run_on "$target" "$mk" || run_on "$target" "$dk" || die "domaine MXL $dom impossible à créer sur $where"
  if [ -n "${MAM_TMPFILES_DIR:-}" ] || run_on "$target" "test -d '$dir'"; then
    run_on "$target" "$rk" || die "règle $dir/mam-mxl.conf impossible à écrire sur $where"
    log "OK domaine MXL $dom sur $where (recréé à chaque démarrage : $dir/mam-mxl.conf)"
  else
    log "ATTENTION domaine MXL $dom sur $where : pas de systemd-tmpfiles ; le recréer après chaque redémarrage (mkdir -p $dom), sinon l'ingest ne démarre pas"
  fi
}

push_workers() {
  [ -z "${MAM_REGISTRY:-}" ] || return 0
  local w mxl_target="" extra
  if [ -n "$(workers)" ] && [ -n "$(mxl_domain)" ]; then mxl_target=$(ingest_target) || exit 1; fi
  for w in $(workers); do
    extra=(); [ -z "$mxl_target" ] || [ "$w" != "$mxl_target" ] || extra=("$MAM_IMAGE_MEDIA_MXL")   # ingest MXL : ce worker seul
    cmd_push_images "$w" "${extra[@]}"
  done
}

node_dir_hint() {   # commande qui donne le dossier des secrets de nœud à l'utilisateur courant (une fois, avec sudo)
  local parent; parent=$(dirname "$NODE_SECRETS")
  printf 'sudo install -d -m 700 -o %s -g %s %s' "$(id -un)" "$(id -gn)" "$NODE_SECRETS"
  [ "$parent" != /etc/mam ] || printf ' && sudo chmod 755 /etc/mam'
}

stack_secret_value() {   # valeur d'un secret Swarm EXISTANT (illisible par l'API Docker), relue dans un conteneur
  # de la pile qui le reçoit sur ce nœud (/run/secrets/NOM, 0444) ; échec si la pile ne tourne pas ici.
  local name=$1 cid v
  for cid in $(docker ps -q --filter "label=com.docker.stack.namespace=$STACK" --filter status=running); do
    v=$(docker exec "$cid" cat "/run/secrets/$name" 2>/dev/null) && [ -n "$v" ] && { printf '%s' "$v"; return 0; }
  done
  return 1
}

ensure_node_secrets() {   # fichiers de nœud de storage-mounter (database_url, mounter_token) manquants ou illisibles :
  # recopiés depuis les secrets Swarm. Cas d'une installation lancée sans droit d'écriture sur $NODE_SECRETS : les
  # secrets Swarm existent, « secrets » les sautait et rien ne pouvait plus recréer ces fichiers.
  local s v missing=0
  for s in "${NODE_FILE_SECRETS[@]}"; do [ -r "$NODE_SECRETS/$s" ] && [ -s "$NODE_SECRETS/$s" ] || missing=1; done
  [ "$missing" = 1 ] || return 0
  (umask 077; mkdir -p "$NODE_SECRETS") 2>/dev/null; [ -w "$NODE_SECRETS" ] && [ -x "$NODE_SECRETS" ] || return 1
  for s in "${NODE_FILE_SECRETS[@]}"; do
    [ -r "$NODE_SECRETS/$s" ] && [ -s "$NODE_SECRETS/$s" ] && continue
    secret_exists "$s" || return 1
    v=$(stack_secret_value "$s") || { log "ATTENTION $NODE_SECRETS/$s : pile non démarrée sur ce nœud, relancer après « deploy »"; return 1; }
    rm -f "$NODE_SECRETS/$s"                               # ancien fichier d'un autre propriétaire (sudo) : remplacé
    (umask 077; printf '%s' "$v" >"$NODE_SECRETS/$s")
    log "recopié depuis le secret Swarm ${STACK}_$s : $NODE_SECRETS/$s (0600)"
  done
}

ensure_peer_token() {   # jeton commun aux services de montage (fichier de nœud du manager)
  [ -r "$NODE_SECRETS/$PEER_SECRET" ] && return 0
  [ -w "$NODE_SECRETS" ] || die "$NODE_SECRETS non inscriptible : $(node_dir_hint)"
  rm -f "$NODE_SECRETS/$PEER_SECRET"                       # ancien fichier illisible (créé sous sudo) : remplacé
  (umask 077; openssl rand -hex 24 | tr -d '\n' >"$NODE_SECRETS/$PEER_SECRET")
  log "créé : $NODE_SECRETS/$PEER_SECRET (jeton des services de montage)"
}

node_role() {   # rôles app/media/ingest d'un nœud (self : le nœud courant), d'après ses étiquettes
  local labels roles=()
  labels=$(docker node inspect "${1:-self}" --format '{{json .Spec.Labels}}' 2>/dev/null || echo '{}')
  [[ "$labels" == *'"mam.app":"true"'* ]] && roles+=(app)
  [[ "$labels" == *'"mam.media":"true"'* ]] && roles+=(media)
  [[ "$labels" == *'"mam.ingest":"true"'* ]] && roles+=(ingest)
  [ ${#roles[@]} -gt 0 ] || roles=(app media ingest)
  local IFS=,; echo "${roles[*]}"
}
self_role() { node_role self; }

cmd_worker_mounter() {   # service de montage secondaire du worker, par SSH (fichier Compose et secrets 0600)
  local target=${1:?USER@HÔTE du worker}
  valid_target "$target" || die "worker invalide : $target"
  images
  ensure_node_secrets || true
  ensure_peer_token
  local name; name=$(rsh "$target" docker info --format "'{{.Name}}'")
  valid_node "$name" || die "nom du worker inattendu : $name"
  local root=${MAM_STORAGE_ROOT:-/srv/mam/storages}
  [[ "$root" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MAM_STORAGE_ROOT invalide : $root"
  local s
  for s in database_url mounter_token "$PEER_SECRET"; do
    [ -r "$NODE_SECRETS/$s" ] || die "$NODE_SECRETS/$s illisible : $(node_dir_hint), puis scripts/swarm.sh worker-mounter $target"
  done
  rsh "$target" 'umask 077; mkdir -p ~/.mam-node/secrets && chmod 700 ~/.mam-node ~/.mam-node/secrets'
  for s in database_url mounter_token "$PEER_SECRET"; do     # contenu par l'entrée standard, jamais en argument
    rsh "$target" "umask 077; cat > ~/.mam-node/secrets/$s" <"$NODE_SECRETS/$s"
  done
  rsh "$target" 'cat > ~/.mam-node/storage-mounter.yml' <"$SWARM_DIR/node/storage-mounter.yml"
  # Le réseau overlay de la pile n'existe sur le worker qu'une fois une tâche de la pile planifiée dessus.
  local i
  for i in $(seq 1 30); do rsh "$target" docker network inspect mam-backend >/dev/null 2>&1 && break; sleep 4; done
  rsh "$target" "$LEGACY_MOUNTER" || true
  rsh "$target" "cd ~/.mam-node && MAM_IMAGE_MOUNTER='$MAM_IMAGE_MOUNTER' MAM_STORAGE_ROOT='$root' MAM_NODE_SECRETS=\$HOME/.mam-node/secrets \
    MOUNTER_PRIMARY=0 MOUNTER_ROLE=$(node_role "$name") MOUNTER_NODE='$name' MOUNTER_ALIAS='storage-mounter-$name' MAM_ENV='${MAM_ENV:-production}' DB_REPLICA_HOST='$(replica_host)' \
    docker compose -f storage-mounter.yml up -d --remove-orphans" || die "service de montage non démarré sur $target"
  log "OK service de montage secondaire sur $name ($target)"
}

cmd_build() {
  MAM_TAG=${1:-${MAM_TAG:-}}; images
  docker build --target runtime -t "$MAM_IMAGE_RUNTIME" .
  docker build --target media -t "$MAM_IMAGE_MEDIA" .
  docker build --target mounter -t "$MAM_IMAGE_MOUNTER" .
  # Ingest MXL : image avec le SDK MXL (20 à 40 min la première fois, cache partagé avec l'image Compose
  # mam-ingest-mxl). Copiée sur le seul worker de l'ingest (push_workers), s'il n'est pas sur ce nœud.
  local mxl=(); if [ -n "$(mxl_domain)" ]; then docker build --target media-mxl -t "$MAM_IMAGE_MEDIA_MXL" .; mxl=("$MAM_IMAGE_MEDIA_MXL"); fi
  if [ -n "${MAM_REGISTRY:-}" ]; then
    for i in "$MAM_IMAGE_RUNTIME" "$MAM_IMAGE_MEDIA" "$MAM_IMAGE_MOUNTER" "${mxl[@]}"; do docker push "$i"; done
  elif [ -n "$(workers)" ]; then
    push_workers
  else
    log "pas de MAM_REGISTRY : images locales (un seul nœud, ou MAM_WORKERS pour les copier sur le worker)"
  fi
  log "OK images $MAM_IMAGE_RUNTIME $MAM_IMAGE_MEDIA $MAM_IMAGE_MOUNTER ${mxl[*]}"
}

# Anciennes images : chaque mise à jour en laisse quatre (environ 6 Go). Un conteneur arrêté (historique des services) retient
# la sienne : il est retiré avec elle. $1 : versions gardées, séparées par des espaces ; $2 : 1 pour supprimer.
CLEAN_SH='
n=0
for i in $(docker images --format "{{.Repository}}:{{.Tag}}" | grep -E "(^|/)mam-(runtime|media|media-mxl|mounter):" | sort -u); do
  case " $KEEP " in *" ${i##*:} "*) continue ;; esac
  docker ps --format "{{.Image}}" | grep -qxF "$i" && continue
  n=$((n + 1)); [ "$APPLY" = 1 ] || { echo "  $i"; continue; }
  docker ps -aq --filter "ancestor=$i" --filter status=exited --filter status=dead --filter status=created | xargs -r docker rm >/dev/null 2>&1
  docker rmi "$i" >/dev/null 2>&1 || { echo "  $i : encore utilisée, gardée"; n=$((n - 1)); }
done
echo "$n image(s) ; disque : $(df -h --output=avail / | tail -n 1 | tr -d " ") libres"'
cmd_clean() {
  local apply=0 keep w
  case "${1:-}" in "") ;; --apply) apply=1 ;; *) die "clean : seule option, --apply" ;; esac
  keep=$(docker service ls --filter "label=com.docker.stack.namespace=$STACK" --format '{{.Image}}' | grep -E '(^|/)mam-' | sed 's/@.*//; s/.*://' | sort -u | tr '\n' ' ')
  [ -n "$keep" ] || die "version en service inconnue (pile « $STACK » absente ?) : rien n'est supprimé"
  local previous; previous=$(sed -n 's/^previous=//p' "${BACKUP_DIR:-$HOME/mam-backups}/upgrade.state" 2>/dev/null | cut -c1-7 || true)
  [ -n "$previous" ] || previous=$(docker images --format '{{.Tag}}' --filter 'reference=*mam-runtime' | grep -vxF -e latest $(printf -- '-e %s ' $keep) | head -n 1 || true)
  keep="$keep$previous"
  log "versions gardées : $keep"
  for w in "" $(workers); do
    log "${w:-ce nœud} :"; run_on "$w" "KEEP='$keep'; APPLY=$apply; $CLEAN_SH" || log "ATTENTION nettoyage incomplet sur ${w:-ce nœud}"
  done
  [ "$apply" = 1 ] || log "rien n'a été supprimé : scripts/swarm.sh clean --apply"
}

DATA_SECRETS=(postgres_password database_url s3_access_key s3_secret_key es_password secret_key)
refuse_new_data_secrets() {   # base existante, secrets perdus : en inventer d'autres la rendrait illisible
  local n w missing=""
  for n in "${DATA_SECRETS[@]}"; do secret_exists "$n" || missing+=" $n"; done
  [ -n "$missing" ] || return 0
  for w in "" $(workers); do
    run_on "$w" "docker volume inspect ${STACK}_pgdata" >/dev/null 2>&1 || continue
    die "une base existe déjà (volume ${STACK}_pgdata sur ${w:-ce nœud}) et ses secrets manquent :$missing.
  Cluster défait par stop-cluster : scripts/swarm.sh start-cluster
  Secrets gardés dans un fichier   : scripts/swarm.sh secrets --from-env FICHIER
  Repartir de zéro, données perdues : supprimer d'abord les volumes ${STACK}_*"
  done
}
cmd_secrets() {
  local from=""
  [ "${1:-}" = "--from-env" ] && from=${2:?fichier .env}
  [ -n "$from" ] || refuse_new_data_secrets
  umask 077
  local node_dir_ok=0
  if mkdir -p "$NODE_SECRETS" 2>/dev/null && [ -w "$NODE_SECRETS" ]; then node_dir_ok=1; chmod 700 "$NODE_SECRETS"; fi
  declare -A values=()
  for pair in "${SECRETS[@]}"; do
    local name=${pair%%:*} var=${pair#*:} value=""
    if secret_exists "$name"; then log "existe : ${STACK}_$name"; continue; fi
    if [ "$name" = grafana_admin_password ] && [ -s secrets/grafana_admin_password ]; then
      # Mot de passe saisi par scripts/install.sh (Compose ou Swarm) : fichier secrets/, jamais le .env.
      value=$(cat secrets/grafana_admin_password); log "repris de secrets/grafana_admin_password : ${STACK}_$name"
    elif [ -n "$from" ]; then
      value=$(grep -E "^${var}=" "$from" | tail -n1 | cut -d= -f2- || true)
      if [ -z "$value" ]; then
        # Secrets de supervision : sans lien avec les données (comptes recréés par « setup », Grafana garde le mot de
        # passe de son volume s'il existe) → générés. Les autres protègent des données existantes : jamais inventés.
        case "$name" in
          grafana_admin_password|es_monitor_password|pg_monitor_password)
            value=$(openssl rand -hex 24); log "info (pas une erreur) : $var non défini dans $from, valeur aléatoire" ;;
          *) die "$var absent de $from (secret lié aux données existantes : le renseigner dans $from)" ;;
        esac
      fi
    elif [ "$name" = database_url ]; then
      [ -n "${values[postgres_password]:-}" ] || die "mam_database_url manquant alors que mam_postgres_password existe : le recréer avec --from-env"
      value="postgresql+psycopg://mam:${values[postgres_password]}@postgres:5432/mam"
    elif [ "$name" = s3_access_key ]; then
      value="mam-$(openssl rand -hex 6)"
    else
      value=$(openssl rand -hex 24)
    fi
    values[$name]=$value
    printf '%s' "$value" | docker secret create --label mam=true "${STACK}_$name" - >/dev/null
    log "créé : ${STACK}_$name"
    # Mot de passe Grafana aléatoire : un secret Swarm ne se relit pas → copie lisible par l'administrateur seulement.
    if [ "$name" = grafana_admin_password ] && [ ! -s secrets/grafana_admin_password ]; then
      mkdir -p secrets && chmod 700 secrets && printf '%s' "$value" >secrets/grafana_admin_password
      chmod 600 secrets/grafana_admin_password
      log "mot de passe Grafana aléatoire : lisible dans $PWD/secrets/grafana_admin_password (sudo cat)"
    fi
    if [[ " ${NODE_FILE_SECRETS[*]} " == *" $name "* ]]; then
      if [ "$node_dir_ok" = 1 ]; then printf '%s' "$value" >"$NODE_SECRETS/$name"; chmod 600 "$NODE_SECRETS/$name"
      else log "ATTENTION $NODE_SECRETS non inscriptible : créer $NODE_SECRETS/$name (0600) sur le nœud média pour storage-mounter"; fi
    fi
  done
  ensure_node_secrets || [ "$node_dir_ok" = 0 ] || log "ATTENTION fichiers de nœud de storage-mounter incomplets : relancer « secrets » une fois la pile déployée"
  log "terminé (valeurs jamais affichées ; un secret Swarm ne se relit pas : conserver la source de --from-env en lieu sûr)"
}

# --- HTTPS (Traefik) -------------------------------------------------------------------------------------------------
override_set() {   # override_set CLÉ VALEUR : réglage de production retenu dans prod.override.env (remplacé ou ajouté)
  local f=$SWARM_DIR/prod.override.env tmp
  [ -f "$f" ] || printf '# Écrit par scripts/swarm.sh (production : certificat HTTPS, sous-réseau) ; non versionné.\n' >"$f"
  tmp=$(mktemp "$SWARM_DIR/.override.XXXXXX")
  awk -v k="$1" -v v="$2" 'BEGIN{FS=OFS="="} $1==k {if (!d) print k "=" v; d=1; next} {print} END{if (!d) print k "=" v}' "$f" >"$tmp"
  mv "$tmp" "$f"
}
cert_hosts() { { openssl x509 -in "$1" -noout -ext subjectAltName 2>/dev/null || true; } | tr ',' '\n' \
  | sed -n -e 's/^ *DNS://p' -e 's/^ *IP Address://p' | paste -sd, -; }
tls_hosts() {   # TLS_HOSTS : noms servis par Traefik (production.env)
  [ -n "${MAM_HOST:-}" ] || die "MAM_HOST absent de $SWARM_DIR/production.env"
  TLS_HOSTS=("$MAM_HOST"); [ -z "${GRAFANA_HOST:-}" ] || TLS_HOSTS+=("$GRAFANA_HOST")
  [ -z "${TRAEFIK_HOST:-}" ] || TLS_HOSTS+=("$TRAEFIK_HOST")
  local ip; for ip in ${MAM_HOST_IPS:+${MAM_HOST_IPS//,/ }}; do TLS_HOSTS+=("$ip"); done
  # Adresse donnée aux émetteurs (RTMPS, sur le nœud de l'ingest) : le même certificat y sert.
  INGEST_TLS_HOST=$(sed -n 's/^INGEST_PUBLIC_HOST=//p' "$SWARM_DIR/mam.env" 2>/dev/null | tail -1)
  [[ "$INGEST_TLS_HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$ ]] || INGEST_TLS_HOST=""
  if [ -n "$INGEST_TLS_HOST" ] && [[ " ${TLS_HOSTS[*]} " != *" $INGEST_TLS_HOST "* ]]; then TLS_HOSTS+=("$INGEST_TLS_HOST"); else INGEST_TLS_HOST=""; fi
}
# Durée du certificat auto-signé (jours) : 10 ans par défaut, jamais au-delà de l'autorité. Appareils Apple (Safari,
# macOS, iOS) : 825 jours au plus, sinon refusé ; MAM_TLS_DAYS=825 dans production.env pour eux.
tls_self_signed() {   # tls_self_signed HÔTE… : autorité locale (créée une fois, 20 ans) puis certificat (MAM_TLS_DAYS)
  local TLS_DAYS=${MAM_TLS_DAYS:-3650}   # lu à l'appel : production.env est chargé après le début du script
  [[ "$TLS_DAYS" =~ ^[0-9]{1,5}$ ]] && [ "$TLS_DAYS" -ge 30 ] || die "MAM_TLS_DAYS : nombre de jours attendu (30 au moins)"
  ( umask 077; mkdir -p "$TLS_DIR"
    cd "$TLS_DIR"
    if [ ! -s ca.key ] || ! openssl x509 -in ca.pem -noout -checkend $((365 * 86400)) >/dev/null 2>&1; then
      openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.pem -days 7300 \
        -subj "/CN=Theia CA locale ($(hostname -s))" -addext "basicConstraints=critical,CA:TRUE" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null || exit 1
      log "autorité locale créée : $TLS_DIR/ca.pem (à importer dans les navigateurs et les postes clients)"
    fi
    local san="" h
    for h; do if valid_ipv4 "$h"; then san+="IP:$h,"; else san+="DNS:$h,"; fi; done; san=${san%,}
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout privkey.pem.new -out cert.csr \
      -subj "/CN=$1" 2>/dev/null || exit 1
    # Identifiants de clé (sujet, autorité) : exigés par les clients TLS stricts (Python 3.13+, X509_STRICT).
    printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n' \
      "$san" >cert.ext
    # Jamais au-delà de l'autorité (un certificat qui lui survit serait refusé) : plafonné à sa fin, moins un jour.
    local ca_end days=$TLS_DAYS
    ca_end=$(date -d "$(openssl x509 -in ca.pem -noout -enddate | cut -d= -f2)" +%s)
    [ $(( (ca_end - $(date +%s)) / 86400 - 1 )) -ge "$days" ] || days=$(( (ca_end - $(date +%s)) / 86400 - 1 ))
    openssl x509 -req -in cert.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days "$days" -extfile cert.ext \
      -out cert.pem.new 2>/dev/null || exit 1
    mv privkey.pem.new privkey.pem; mv cert.pem.new cert.pem; cat cert.pem ca.pem >fullchain.pem
    rm -f cert.csr cert.ext; chmod 644 ca.pem cert.pem fullchain.pem
  ) || die "certificat auto-signé non créé (openssl, dossier $TLS_DIR)"
}
tls_store() {   # tls_store CERT CLÉ TYPE [SUFFIXE] : secrets Swarm étiquetés (type, noms couverts, expiration)
  local cert=$1 key=$2 kind=$3 suffix=${4:-} hosts exp
  hosts=$(cert_hosts "$cert"); exp=$(date -d "$(openssl x509 -in "$cert" -noout -enddate | cut -d= -f2)" +%s)
  # Un secret Swarm est immuable : nom horodaté si le nom de base existe déjà (renouvellement sans coupure).
  if [ -z "$suffix" ] && docker secret inspect mam_tls_cert >/dev/null 2>&1; then suffix=_$(date +%Y%m%d%H%M%S); fi
  local labels=(--label mam=true --label "mam.tls=$kind" --label "mam.tls.hosts=$hosts" --label "mam.tls.expires=$exp")
  docker secret create "${labels[@]}" "mam_tls_cert$suffix" "$cert" >/dev/null || die "secret mam_tls_cert$suffix non créé"
  docker secret create "${labels[@]}" "mam_tls_key$suffix" "$key" >/dev/null || die "secret mam_tls_key$suffix non créé"
  override_set MAM_SECRET_TLS_CERT "mam_tls_cert$suffix"; override_set MAM_SECRET_TLS_KEY "mam_tls_key$suffix"
  export MAM_SECRET_TLS_CERT=mam_tls_cert$suffix MAM_SECRET_TLS_KEY=mam_tls_key$suffix
  log "OK certificat HTTPS ($kind) : secrets mam_tls_cert$suffix / mam_tls_key$suffix, noms ${hosts:-?}, expire le $(date -d "@$exp" +%F)"
}
cmd_tls() {
  if [ "${1:-}" = --self-signed ]; then
    load_env prod; tls_hosts
    tls_self_signed "${TLS_HOSTS[@]}"; tls_store "$TLS_DIR/fullchain.pem" "$TLS_DIR/privkey.pem" self-signed; return
  fi
  local cert=${1:?certificat PEM (chaîne complète), ou --self-signed} key=${2:?clé privée PEM}
  openssl x509 -in "$cert" -noout -subject -enddate >&2 || die "certificat illisible : $cert"
  openssl pkey -in "$key" -noout 2>/dev/null || die "clé illisible : $key"
  [ "$(openssl x509 -in "$cert" -noout -pubkey | sha256sum)" = "$(openssl pkey -in "$key" -pubout | sha256sum)" ] \
    || die "la clé ne correspond pas au certificat"
  tls_store "$cert" "$key" provided "${3:-}"
  log "pris en compte au prochain : scripts/swarm.sh deploy prod"
}
secret_label() { docker secret inspect "$1" --format "{{index .Spec.Labels \"$2\"}}" 2>/dev/null || true; }
ensure_tls() {   # deploy prod : certificat présent, couvrant MAM_HOST / GRAFANA_HOST, valable encore 30 jours
  local cert=${MAM_SECRET_TLS_CERT:-mam_tls_cert} key=${MAM_SECRET_TLS_KEY:-mam_tls_key} hosts h issue="" kind shosts exp
  tls_hosts; hosts=("${TLS_HOSTS[@]}")
  if ! docker secret inspect "$cert" >/dev/null 2>&1 || ! docker secret inspect "$key" >/dev/null 2>&1; then
    log "aucun certificat HTTPS ($cert) : certificat auto-signé pour ${hosts[*]} (certificat réel : scripts/swarm.sh tls CERT CLÉ)"
    tls_self_signed "${hosts[@]}"; tls_store "$TLS_DIR/fullchain.pem" "$TLS_DIR/privkey.pem" self-signed; return
  fi
  kind=$(secret_label "$cert" mam.tls); shosts=$(secret_label "$cert" mam.tls.hosts); exp=$(secret_label "$cert" mam.tls.expires)
  [ -n "$shosts" ] || { log "certificat HTTPS $cert : créé hors de ce script, non contrôlé"; return 0; }
  for h in "${hosts[@]}"; do
    [[ ",$shosts," == *",$h,"* ]] && continue
    # Certificat fourni : une adresse IP privée n'y figure jamais. Sans effet sur l'interface, seul RTMPS est concerné.
    if [ "$h" = "$INGEST_TLS_HOST" ] && [ "$kind" != self-signed ]; then
      log "note : RTMPS demande un nom couvert par le certificat ($shosts) dans INGEST_PUBLIC_HOST ; actuel : $h"; continue
    fi
    issue="$h absent du certificat ($shosts)"
  done
  if [[ "$exp" =~ ^[0-9]+$ ]] && [ "$exp" -lt $(( $(date +%s) + 30 * 86400 )) ]; then issue="expire le $(date -d "@$exp" +%F)"; fi
  # Auto-signé d'une version précédente sans identifiant d'autorité : refusé par les clients stricts, renouvelé.
  if [ "$kind" = self-signed ] && [ -s "$TLS_DIR/cert.pem" ] \
     && ! openssl x509 -in "$TLS_DIR/cert.pem" -noout -ext authorityKeyIdentifier 2>/dev/null | grep -q "Authority Key Identifier"; then
    issue="sans identifiant d'autorité (refusé par les clients TLS stricts)"
  fi
  if [ -z "$issue" ]; then log "OK certificat HTTPS $cert ($kind, ${shosts}, jusqu'au $(date -d "@$exp" +%F))"; return 0; fi
  if [ "$kind" = self-signed ]; then
    log "certificat auto-signé renouvelé : $issue"
    tls_self_signed "${hosts[@]}"; tls_store "$TLS_DIR/fullchain.pem" "$TLS_DIR/privkey.pem" self-signed
  else
    log "ATTENTION certificat HTTPS $cert : $issue — fournir le nouveau : scripts/swarm.sh tls CERT CLÉ, puis deploy prod"
  fi
}
# Tableau de bord Traefik : identifiant (TRAEFIK_DASHBOARD_USER, admin ; mémorisé dans prod.override.env) et mot de
# passe ; mot de passe lisible par l'administrateur dans secrets/traefik_dashboard_password (0600), secret Swarm
# « utilisateur:empreinte » (htpasswd).
DASH_PASS_FILE=secrets/traefik_dashboard_password
dashboard_store() {   # dashboard_store [SUFFIXE] : secret mam_traefik_users$SUFFIXE depuis le mot de passe du fichier
  local suffix=${1:-} user=${TRAEFIK_DASHBOARD_USER:-admin} hash
  [[ "$user" =~ ^[A-Za-z0-9._@-]{1,64}$ ]] || die "TRAEFIK_DASHBOARD_USER invalide : $user"
  hash=$(openssl passwd -apr1 -stdin < "$DASH_PASS_FILE") || die "empreinte du mot de passe du tableau de bord non calculée"
  printf '%s:%s\n' "$user" "$hash" | docker secret create --label mam=true --label mam.traefik.users=true \
    "mam_traefik_users$suffix" - >/dev/null || die "secret mam_traefik_users$suffix non créé"
  override_set MAM_SECRET_TRAEFIK_USERS "mam_traefik_users$suffix"; export MAM_SECRET_TRAEFIK_USERS=mam_traefik_users$suffix
  override_set TRAEFIK_DASHBOARD_USER "$user"; export TRAEFIK_DASHBOARD_USER=$user
  log "OK tableau de bord Traefik : utilisateur « $user », mot de passe dans $PWD/$DASH_PASS_FILE"
}
new_dashboard_password() { ( umask 077; mkdir -p secrets; openssl rand -base64 18 | tr -d '\n' > "$DASH_PASS_FILE" ); }
ensure_dashboard() {   # deploy prod : identifiants du tableau de bord présents (créés une fois)
  docker secret inspect "${MAM_SECRET_TRAEFIK_USERS:-mam_traefik_users}" >/dev/null 2>&1 && return 0
  [ -s "$DASH_PASS_FILE" ] || new_dashboard_password
  dashboard_store ""
}
dash_pass_ok() { [ ${#1} -ge 12 ] && [ ${#1} -le 128 ] && ! [[ "$1" =~ [[:cntrl:]] ]]; }
cmd_dashboard_password() {   # nouveaux identifiants du tableau de bord (nouveau secret horodaté), appliqués au deploy prod
  local user="" file="" keep=0 pass
  while [ $# -gt 0 ]; do
    case "$1" in
      --user) [ -n "${2:-}" ] || die "--user : nom manquant"; user=$2; shift ;;
      --password-file) [ -r "${2:-}" ] || die "--password-file : fichier illisible"; file=$2; shift ;;
      --keep) keep=1 ;;
      *) die "dashboard-password : option inconnue $1" ;;
    esac
    shift
  done
  load_env prod
  [ -z "$user" ] || TRAEFIK_DASHBOARD_USER=$user
  if [ -n "$file" ]; then
    IFS= read -r pass <"$file" || true
    dash_pass_ok "$pass" || die "--password-file : mot de passe de 12 à 128 caractères attendu, sans caractère de contrôle"
    ( umask 077; mkdir -p secrets; printf '%s' "$pass" > "$DASH_PASS_FILE.tmp" ) && mv "$DASH_PASS_FILE.tmp" "$DASH_PASS_FILE"
    pass=
  elif [ "$keep" = 1 ]; then
    [ -s "$DASH_PASS_FILE" ] || die "--keep : $DASH_PASS_FILE absent ou vide"
  else
    new_dashboard_password
  fi
  dashboard_store "_$(date +%Y%m%d%H%M%S)"
  log "pris en compte au prochain : scripts/swarm.sh deploy prod"
}
prune_tls() {   # anciens certificats (étiquette mam.tls) : retirés une fois plus utilisés par Traefik
  local s
  for s in $(docker secret ls --filter label=mam.tls --format '{{.Name}}'); do
    [ "$s" = "${MAM_SECRET_TLS_CERT:-mam_tls_cert}" ] || [ "$s" = "${MAM_SECRET_TLS_KEY:-mam_tls_key}" ] && continue
    docker secret rm "$s" >/dev/null 2>&1 && log "ancien certificat retiré : $s" || true
  done
  for s in $(docker secret ls --filter label=mam.traefik.users --format '{{.Name}}'); do
    [ "$s" = "${MAM_SECRET_TRAEFIK_USERS:-mam_traefik_users}" ] && continue
    docker secret rm "$s" >/dev/null 2>&1 && log "anciens identifiants du tableau de bord retirés : $s" || true
  done
}
check_backend_network() {   # production : réseau mam-backend déjà créé (par un déploiement local, sans ses options)
  docker network inspect mam-backend >/dev/null 2>&1 || return 0
  local sub enc want=${MAM_BACKEND_SUBNET:-10.231.0.0/16}
  sub=$(docker network inspect mam-backend --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' | awk '{print $1}')
  enc=$(docker network inspect mam-backend --format '{{index .Options "encrypted"}}' 2>/dev/null || true)
  if [ -n "$sub" ] && [ "$sub" != "$want" ]; then
    # Seule source de confiance pour X-Forwarded-For : sinon tous les clients auraient l'IP de Traefik.
    log "réseau mam-backend existant sur $sub (attendu $want) : MAM_BACKEND_SUBNET=$sub retenu (prod.override.env)"
    override_set MAM_BACKEND_SUBNET "$sub"; export MAM_BACKEND_SUBNET=$sub
  fi
  [ -n "$enc" ] || log "ATTENTION réseau mam-backend non chiffré (créé par un déploiement local) : chiffré seulement à sa recréation (scripts/swarm.sh rm, puis deploy prod, mounter et worker-mounter)"
}

stack_files() {   # $1 : local | prod ; puis options
  local env=$1; shift
  local files=(-c "$SWARM_DIR/stack.yml")
  local logs=1 mon=1
  for o in "$@"; do case "$o" in --no-logs) logs=0 ;; --no-monitoring) mon=0 ;; *) die "option inconnue : $o" ;; esac; done
  [ $logs = 1 ] && files+=(-c "$SWARM_DIR/stack.logs.yml")
  [ $mon = 1 ] && files+=(-c "$SWARM_DIR/stack.monitoring.yml")
  files+=(-c "$SWARM_DIR/stack.$env.yml")
  [ "$env" != prod ] || [ -z "${MAM_HOST_IPS:-}" ] || files+=(-c "$SWARM_DIR/stack.prod.ip.yml")
  [ $mon = 1 ] && files+=(-c "$SWARM_DIR/stack.$env.observability.yml")
  [ -z "$(mxl_domain)" ] || files+=(-c "$SWARM_DIR/stack.mxl.yml")
  [ -z "$(aspera_dir)" ] || files+=(-c "$SWARM_DIR/stack.aspera.yml")
  [ -z "${DB_REPLICA_HOST:-}" ] || files+=(-c "$SWARM_DIR/stack.replica.yml")
  printf '%s\n' "${files[@]}"
}

cap_api_replicas() {   # local : API publiée en mode « host » (stack.local.yml) → une seule tâche api par nœud mam.app
  # Au-delà, les tâches en trop restent « Pending » (host-mode port already in use) et le déploiement ne converge jamais.
  local app want=${API_REPLICAS:-1}
  app=$(docker node ls -q --filter node.label=mam.app=true 2>/dev/null | grep -c . || true)
  if [ "${app:-0}" -ge 1 ] && [ "$want" -gt "$app" ] 2>/dev/null; then
    log "API_REPLICAS=$want ramené à $app : en local, le port de l'API est publié sur le nœud (mode host), un réplica par nœud mam.app ($app)"
    API_REPLICAS=$app; export API_REPLICAS
  fi
}

cmd_deploy() {
  local env=${1:?local ou prod}; shift
  load_env "$env"
  check_datastores                   # avant tout : volumes d'une version précédente à migrer
  [ "$env" != local ] || cap_api_replicas
  MAM_CONFIG_VERSION=$(config_version); export MAM_CONFIG_VERSION
  ensure_replica; pg_config_version
  mapfile -t files < <(stack_files "$env" "$@")
  push_workers                       # images du worker à jour (rien si déjà identiques)
  ensure_storage_roots; ensure_backup_root
  local dom; dom=$(mxl_domain); [ -z "$dom" ] || ensure_mxl_domain "$dom"
  ASPERA_DIR=$(aspera_dir); export ASPERA_DIR
  if [ "$env" = prod ]; then check_backend_network; ensure_tls; ensure_dashboard; fi
  # Lanceur FFmpeg passé en mode global (un par nœud media) : Swarm refuse de changer le mode d'un service existant.
  # L'ancien est retiré juste avant (jobs FFmpeg en cours interrompus puis repris par la file ; aucune donnée perdue).
  if [ "$(docker service inspect "${STACK}_ffmpeg-launcher" --format '{{if .Spec.Mode.Replicated}}r{{end}}' 2>/dev/null)" = r ]; then
    log "lanceur FFmpeg : passage en un lanceur par nœud media (ancien service retiré, jobs en cours repris par la file)"
    docker service rm "${STACK}_ffmpeg-launcher" >/dev/null
  fi
  log "déploiement $env (images $MAM_TAG, configs $MAM_CONFIG_VERSION)"
  # Sans --detach=false : Docker attendrait sans fin (« waiting for new tasks ») un service global sans nœud éligible,
  # tel transcoder-extra avec un seul worker media. L'attente est faite ici, service par service, avec un délai.
  FAILED_BEFORE=$(failed_tasks | tr '\n' ' ')   # échecs antérieurs : ignorés par la détection d'échec en boucle
  docker stack deploy --with-registry-auth --prune --detach=true "${files[@]}" "$STACK"
  wait_converged || die "déploiement incomplet : services ci-dessus (docker service ps NOM --no-trunc ; scripts/swarm.sh status)"
  check_updates || die "déploiement incomplet : service(s) revenu(s) à l'ancienne version (ci-dessus)"
  [ "$env" != prod ] || prune_tls
  ensure_mounters
  log "OK pile déployée : scripts/swarm.sh status"
}

ensure_mounters() {   # services de montage SMB/NFS (Compose, hors pile) : démarrés ou mis à l'image du déploiement
  # Hors de la pile : « swarm.sh rm » les arrête et « docker stack deploy » ne les connaît pas. Sans le principal, l'API
  # ne monte ni ne lit aucun stockage SMB/NFS. Rien ne change si le conteneur tourne déjà avec la bonne image.
  local w
  ( cmd_mounter ) >/dev/null || log "KO service de montage principal non démarré : scripts/swarm.sh mounter"
  for w in $(workers); do
    ( cmd_worker_mounter "$w" ) >/dev/null || log "KO service de montage du worker $w : scripts/swarm.sh worker-mounter $w"
  done
}

mounter_healthy() {   # mounter_healthy [COMMANDE…] : storage-mounter sain (jusqu'à 90 s après un (re)démarrage)
  local i state
  for i in $(seq 1 18); do
    # Sans espace dans le format : rsh perd les guillemets. Un seul relevé par essai : entre deux commandes, le conteneur pouvait passer de « starting » à « healthy » et être dit absent.
    state=$("$@" docker ps -a --filter name=storage-mounter --format '{{.State}}/{{.Status}}' 2>/dev/null) || state=""
    case "$state" in
      *"(healthy)"*) return 0 ;;
      *"(health: starting)"*|created*|restarting*) ;;
      *) return 1 ;;
    esac
    sleep 5
  done
  return 1
}

check_datastores() {   # volumes de données d'une version précédente : migration requise avant le déploiement
  if [ "$(docker node inspect self --format '{{index .Spec.Labels "mam.data"}}' 2>/dev/null)" != true ]; then
    log "volumes de données sur un autre nœud : y lancer scripts/upgrade-datastores.sh --check avant une mise à jour"
    return 0
  fi
  scripts/upgrade-datastores.sh --check >&2 \
    || die "données à migrer (PostgreSQL 18, Valkey) : scripts/swarm.sh backup, scripts/swarm.sh rm, scripts/upgrade-datastores.sh, puis redéployer"
}

failed_tasks() {   # identifiants des tâches de la pile terminées en échec (historique Swarm)
  docker stack ps "$STACK" --filter desired-state=shutdown --format '{{.ID}} {{.CurrentState}}' 2>/dev/null \
    | awk '$2 == "Failed" || $2 == "Rejected" {print $1}' || true
}

service_diagnosis() {   # service_diagnosis SERVICE : dernière erreur de tâche, extrait des logs, cause probable, remède
  local s=$1 err logs d task
  # Dernière tâche en échec (ou en attente) : son erreur Swarm et ses propres logs, plus parlants que ceux du service
  # entier quand une autre réplique tourne.
  read -r task err < <(docker service ps "$s" --no-trunc --format '{{.ID}} {{.CurrentState}} : {{.Error}}' 2>/dev/null \
        | awk '$2 ~ /^(Failed|Rejected|Pending)$/' | head -n1) || true
  logs=$( { [ -z "${task:-}" ] || docker service logs --tail 80 --raw "$task" 2>&1; } || true)
  [ -n "$logs" ] || logs=$(docker service logs --tail 80 --no-task-ids --raw "$s" 2>&1 || true)
  log "  $s${err:+ — $err}"
  local line; while IFS= read -r line; do [ -n "$line" ] && log "    | $line"; done < <(diagnose_excerpt <<<"$logs")
  if d=$(printf '%s\n%s\n' "$err" "$logs" | diagnose_cause swarm); then
    log "    cause probable : $(sed -n 1p <<<"$d")"
    log "    remède : $(sed -n 2p <<<"$d")"
    return 0
  fi
  log "    cause non reconnue : docker service logs $s ; docker service ps $s --no-trunc"
  return 1
}

pending_services() {   # « NOM ACTUEL/VOULU » des services pas encore à leur nombre de tâches (global sans nœud : 0/0)
  docker stack services "$STACK" --format '{{.Name}} {{.Replicas}}' \
    | awk '{split($2, r, "/"); if (r[1] != r[2]) print $1, $2}'
}

wait_converged() {   # attend que tous les services tournent ; MAM_DEPLOY_TIMEOUT secondes au plus (défaut 900)
  # Un service qui échoue en boucle (MAM_DEPLOY_MAX_FAILURES nouvelles tâches en échec, défaut 3) pour une cause
  # reconnue (mot de passe de la base, image absente…) arrête l'attente tout de suite, avec la cause et le remède.
  local timeout=${MAM_DEPLOY_TIMEOUT:-900} start=$SECONDS pending s n before=" ${FAILED_BEFORE:-} "
  local max=${MAM_DEPLOY_MAX_FAILURES:-3}
  sleep "${MAM_DEPLOY_POLL:-10}"
  while pending=$(pending_services); [ -n "$pending" ]; do
    if (( SECONDS - start >= timeout )); then
      log "services non démarrés après ${timeout} s :"
      while read -r s _; do service_diagnosis "$s" || true; done <<<"$pending"
      return 1
    fi
    while read -r s _; do
      n=0; local id
      for id in $(docker service ps "$s" --filter desired-state=shutdown --format '{{.ID}} {{.CurrentState}}' 2>/dev/null \
                  | awk '$2 == "Failed" || $2 == "Rejected" {print $1}'); do
        [[ "$before" == *" $id "* ]] || n=$((n + 1))
      done
      if [ "$n" -ge "$max" ]; then
        log "$s échoue en boucle ($n tâches en échec depuis le déploiement) :"
        if service_diagnosis "$s"; then return 1; fi
        before+=" $(failed_tasks | tr '\n' ' ') "      # cause inconnue : affichée une fois, l'attente continue
      fi
    done <<<"$pending"
    log "démarrage : $(wc -l <<<"$pending") service(s) en attente ($(awk '{printf "%s%s", (NR>1?", ":""), $1}' <<<"$pending"))"
    sleep "${MAM_DEPLOY_POLL:-10}"
  done
  log "OK tous les services ont démarré"
}

check_updates() {   # mises à jour terminées, et aucun service de Theia revenu à une ancienne image
  # Une nouvelle tâche qui échoue pendant la surveillance de la mise à jour (ex. : ingest démarré pendant le redémarrage
  # de PostgreSQL) fait revenir Swarm à l'ancienne version ; l'ancienne tâche tourne, wait_converged ne voit rien.
  local timeout=${MAM_DEPLOY_TIMEOUT:-900} start=$SECONDS s state image bad=0
  while :; do
    local busy=""
    for s in $(docker stack services "$STACK" --format '{{.Name}}'); do
      state=$(docker service inspect "$s" --format '{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}' 2>/dev/null)
      case "$state" in updating|rollback_started) busy+=" $s" ;; esac
    done
    [ -n "$busy" ] || break
    (( SECONDS - start < timeout )) || { log "mise à jour non terminée après ${timeout} s :$busy"; return 1; }
    log "mise à jour en cours :$busy"
    sleep "${MAM_DEPLOY_POLL:-10}"
  done
  for s in $(docker stack services "$STACK" --format '{{.Name}}'); do
    image=$(docker service inspect "$s" --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' 2>/dev/null)
    case "${image%%@*}" in mam-*:*) ;; *) continue ;; esac
    [ "${image%%@*}" != "${image%%:*}:$MAM_TAG" ] || continue
    state=$(docker service inspect "$s" --format '{{if .UpdateStatus}}{{.UpdateStatus.State}} : {{.UpdateStatus.Message}}{{end}}' 2>/dev/null)
    log "ERREUR $s tourne sur ${image%%@*} au lieu de $MAM_TAG${state:+ ($state)} ; cause : docker service ps $s --no-trunc ;" \
        "relancer la mise à jour : docker service update --image ${image%%:*}:$MAM_TAG $s"
    bad=1
  done
  [ "$bad" = 0 ]
}

cmd_render() {   # rendu complet de la pile (contrôle hors déploiement)
  local env=${1:?local ou prod}; shift
  load_env "$env"
  MAM_CONFIG_VERSION=$(config_version); export MAM_CONFIG_VERSION
  DB_REPLICA_HOST=${DB_REPLICA_HOST-$(replica_host)}; export DB_REPLICA_HOST; pg_config_version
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
  run_job migrate "${sec[@]}" -e DB_REPLICA_HOST="$(replica_host)" -e DATABASE_URL_FILE=/run/secrets/database_url \
    --constraint node.labels.mam.app==true "$MAM_IMAGE_RUNTIME" alembic upgrade head
}

cmd_setup() {
  images
  mapfile -t sec < <(app_secret_args database_url es_password es_monitor_password pg_monitor_password)
  run_job setup "${sec[@]}" -e DB_REPLICA_HOST="$(replica_host)" \
    -e DATABASE_URL_FILE=/run/secrets/database_url -e ES_PASSWORD_FILE=/run/secrets/es_password \
    -e ES_MONITOR_PASSWORD_FILE=/run/secrets/es_monitor_password -e PG_MONITOR_PASSWORD_FILE=/run/secrets/pg_monitor_password \
    -e ES_URL=http://elasticsearch:9200 "$MAM_IMAGE_RUNTIME" python -m mam.observability_setup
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
  run_job reindex "${sec[@]}" -e DB_REPLICA_HOST="$(replica_host)" -e DATABASE_URL_FILE=/run/secrets/database_url -e ES_PASSWORD_FILE=/run/secrets/es_password \
    --env-file "$SWARM_DIR/mam.env" "$MAM_IMAGE_RUNTIME" python -m mam.cli reindex "$@"
}

cmd_mounter() {   # service de montage PRINCIPAL, sur ce nœud (manager, nœud app : celui que l'API joint)
  images
  ensure_node_secrets || true
  [ -r "$NODE_SECRETS/database_url" ] && [ -r "$NODE_SECRETS/mounter_token" ] \
    || die "$NODE_SECRETS/database_url et mounter_token illisibles : $(node_dir_hint), puis scripts/swarm.sh mounter (pile déployée)"
  ensure_peer_token
  local name; name=$(docker info --format '{{.Name}}')
  # Nom de nœud seulement s'il y a des workers (état par nœud) ; un seul nœud : inchangé.
  [ -n "$(workers)" ] && valid_node "$name" || name=""
  sh -c "$LEGACY_MOUNTER" || true
  MOUNTER_PRIMARY=1 MOUNTER_NODE=$name MOUNTER_ROLE=$(self_role) MOUNTER_ALIAS=storage-mounter DB_REPLICA_HOST=$(replica_host) \
    docker compose -f "$SWARM_DIR/node/storage-mounter.yml" up -d --remove-orphans
}

cmd_status() {
  echo "Nœuds (étiquettes de placement) :"
  local n; for n in $(docker node ls -q); do
    docker node inspect "$n" --format '  {{.Description.Hostname}} {{.Spec.Role}} {{.Status.State}} {{range $k, $v := .Spec.Labels}}{{$k}} {{end}}'
  done
  echo
  docker stack services "$STACK" --format 'table {{.Name}}\t{{.Mode}}\t{{.Replicas}}\t{{.Image}}'
  local bad
  bad=$(docker stack ps "$STACK" --filter desired-state=running --format '{{.Name}} {{.CurrentState}} {{.Error}}' | grep -v ' Running' || true)
  [ -z "$bad" ] || { echo; echo "Tâches non démarrées :"; echo "$bad"; }
  local pending; pending=$(pending_services)
  if [ -n "$pending" ]; then
    echo; echo "Diagnostic des services incomplets :"
    while read -r s _; do service_diagnosis "$s" || true; done <<<"$pending"
  fi
}

check_url() {   # check_url URL : /ready ; en HTTPS, redirection depuis HTTP aussi (code 1 : échec)
  local url=$1 copts=() res=0
  if [[ "$url" == https://* ]]; then
    # Production : Traefik interrogé sur ce nœud (manager) sous le nom servi, même si le DNS ne le résout pas ici.
    local host=${url#https://}; host=${host%%/*}; host=${host%%:*}
    valid_ipv4 "$host" || getent hosts "$host" >/dev/null 2>&1 \
      || copts+=(--resolve "$host:443:127.0.0.1" --resolve "$host:80:127.0.0.1")
    # Certificat auto-signé : vérifié avec l'autorité locale (jamais sans vérification).
    if ! curl -fsS -m 10 "${copts[@]}" -o /dev/null "$url/ready" 2>/dev/null && [ -s "$TLS_DIR/ca.pem" ]; then
      copts+=(--cacert "$TLS_DIR/ca.pem")
    fi
    local redir; redir=$(curl -s -m 10 "${copts[@]}" -o /dev/null -w '%{http_code} %{redirect_url}' "http://$host/" || true)
    if [[ "$redir" =~ ^30[1278]\ https:// ]]; then log "OK http://$host → HTTPS"
    elif curl -fsS -m 10 "${copts[@]}" -o /dev/null "http://$host/ready" 2>/dev/null; then log "OK http://$host répond sans HTTPS (Paramètres → Connexions → HTTPS : désactivé)"
    else log "KO http://$host : pas de redirection HTTPS ($redir)"; res=1; fi
  fi
  if curl -fsS -m 10 "${copts[@]}" "$url/ready" >/dev/null; then log "OK $url/ready"; else log "KO $url/ready"; res=1; fi
  return $res
}
cmd_verify() {   # verify [URL…] : la première pour les contrôles généraux ; chaque URL : /ready (et HTTPS)
  local url=${1:-http://127.0.0.1:${MAM_HTTP_PORT:-8000}} ok=1 more=("${@:2}")
  while read -r name replicas; do
    local cur=${replicas%%/*} want=${replicas#*/}; want=${want%% *}
    if [ "$cur" != "$want" ]; then log "KO $name $replicas"; ok=0; else log "OK $name $replicas"; fi
  done < <(docker stack services "$STACK" --format '{{.Name}} {{.Replicas}}')
  local u; for u in "$url" "${more[@]}"; do check_url "$u" || ok=0; done
  if mounter_healthy; then log "OK service de montage principal (stockages SMB/NFS)"
  else log "KO service de montage principal absent ou en échec (scripts/swarm.sh mounter)"; ok=0; fi
  local jobs w n; jobs=$(docker ps -q --filter label=mam.ffmpeg-job | wc -l)
  for w in $(workers); do                       # workers : les conteneurs FFmpeg tournent sur eux
    n=$(rsh "$w" docker ps -q --filter label=mam.ffmpeg-job 2>/dev/null | wc -l) || n=0
    jobs=$((jobs + n))
    if mounter_healthy rsh "$w"; then log "OK service de montage du worker $w"
    else log "KO service de montage du worker $w (scripts/swarm.sh worker-mounter $w)"; ok=0; fi
  done
  if [ -n "$(replica_host)" ]; then cmd_db_status || ok=0; fi
  n=$((24 * ${FFMPEG_NODES:-1}))
  [ "$jobs" -le "$n" ] && log "OK conteneurs FFmpeg actifs (tous nœuds) : $jobs ($n au plus)" || { log "KO $jobs conteneurs FFmpeg"; ok=0; }
  [ $ok = 1 ] || die "vérification en échec"
}

# Conteneurs hors de la pile : service de montage (arrêt propre : il démonte les partages), jobs FFmpeg, relevé du GPU.
EXTRAS_SH='docker ps -q --filter label=com.docker.compose.project=mam --filter label=com.docker.compose.service=mounter | xargs -r docker stop -t 30 >/dev/null
docker ps -aq --filter label=com.docker.compose.project=mam --filter label=com.docker.compose.service=mounter | xargs -r docker rm -f >/dev/null
for l in mam.ffmpeg-job mam.gpu-watch; do docker ps -aq --filter label=$l | xargs -r docker rm -f >/dev/null; done'
cmd_rm() {   # retire la pile et ces conteneurs, sur chaque nœud ; volumes et secrets gardés
  local w
  docker stack rm "$STACK"
  for w in "" $(workers); do run_on "$w" "$EXTRAS_SH" || log "ATTENTION conteneurs annexes non retirés sur ${w:-ce nœud}"; done
}

cmd_setup_code() {   # code d'installation (/setup) : calculé dans un conteneur api de CE nœud (secret mam_secret_key)
  local cid
  cid=$(docker ps -q --filter "label=com.docker.swarm.service.name=${STACK}_api" --filter status=running | head -n1)
  [ -n "$cid" ] || die "aucun conteneur ${STACK}_api sur ce nœud : lancer la commande sur un nœud mam.app (docker service ps ${STACK}_api)"
  docker exec "$cid" python -m mam.cli setup-code
}

case "${1:-}" in
  setup-code) cmd_setup_code ;;
  label) shift; cmd_label "$@" ;;
  unlabel) shift; cmd_unlabel "$@" ;;
  join) shift; cmd_join "$@" ;;
  push-images) shift; cmd_push_images "$@" ;;
  clean) shift; cmd_clean "$@" ;;
  worker-mounter) shift; cmd_worker_mounter "$@" ;;
  build) shift; cmd_build "$@" ;;
  secrets) shift; cmd_secrets "$@" ;;
  tls) shift; cmd_tls "$@" ;;
  dashboard-password) shift; cmd_dashboard_password "$@" ;;
  deploy) shift; cmd_deploy "$@" ;;
  render) shift; cmd_render "$@" ;;
  migrate) cmd_migrate ;;
  setup) cmd_setup ;;
  reindex) shift; cmd_reindex "$@" ;;
  mounter) cmd_mounter ;;
  status) cmd_status ;;
  verify) shift; cmd_verify "$@" ;;
  db-status) cmd_db_status ;;
  db-switchover) cmd_db_switchover ;;
  db-promote) shift; cmd_db_promote "$@" ;;
  backup) shift; exec scripts/backup.sh "$@" ;;
  restore) shift; exec scripts/restore.sh "$@" ;;
  rm) cmd_rm ;;
  stop-cluster|start-cluster)
    # shellcheck source=lib/cluster.sh
    . scripts/lib/cluster.sh
    c=$1; shift; "cmd_${c/-/_}" "$@" ;;
  *) sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 2 ;;
esac
