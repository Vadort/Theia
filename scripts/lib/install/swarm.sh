# shellcheck shell=bash
# scripts/install.sh — installation en mode Docker Swarm.
# Chargé par scripts/install.sh, jamais lancé seul.

swarm_install() {
  local env_file=deploy/swarm/local.override.env sw="scripts/swarm.sh"
  # Port HTTP : option ou réponse > valeur précédente des réglages du cluster (liens et vérifications ci-dessous).
  [ -n "$API_PORT" ] || API_PORT=$(grep -m1 '^MAM_HTTP_PORT=[0-9]\{1,5\}$' "$env_file" 2>/dev/null | cut -d= -f2- || true)
  step "Installation en mode Docker Swarm (pile « mam », réplicas)"
  # Environnement : local (HTTP direct) ou production (HTTPS par Traefik). Option ou réponse à la première question
  # du script > choix précédent > local.
  local deploy_env prev_deploy pe=deploy/swarm/production.env
  prev_deploy=$(grep -h '^MAM_INSTALL_DEPLOY=' "$env_file" 2>/dev/null | tail -n1 | cut -d= -f2- || true)
  [ "$prev_deploy" = prod ] || prev_deploy=local
  case "$HTTPS_OPT" in
    off) deploy_env=local ;;
    "") deploy_env=""; [ -z "$GRAFANA_HOST_OPT$TLS_CERT_OPT$HTTPS_IP_OPT" ] || deploy_env=prod ;;
    *) deploy_env=prod ;;
  esac
  deploy_env=${deploy_env:-$prev_deploy}
  local mam_host="" gf_host="" host_ips="" app_url="http://127.0.0.1:${API_PORT:-8000}" verify_urls=()
  APP_CURL=()
  if [ "$deploy_env" = prod ]; then
    step "HTTPS par Traefik (production)"
    local old_mh old_gh old_ips="" ips_known=0
    # Choix d'accès par IP connu seulement d'un production.env déjà en place (l'exemple porte MAM_HOST_IPS vide).
    if [ -f "$pe" ] && grep -q '^MAM_HOST_IPS=' "$pe"; then ips_known=1; old_ips=$(grep -m1 '^MAM_HOST_IPS=' "$pe" | cut -d= -f2-); fi
    [ -f "$pe" ] || { cp deploy/swarm/production.env.example "$pe"; ok "$pe créé (hôtes, ressources de production)"; }
    old_mh=$(grep -m1 '^MAM_HOST=' "$pe" | cut -d= -f2- || true); old_gh=$(grep -m1 '^GRAFANA_HOST=' "$pe" | cut -d= -f2- || true)
    [[ "$old_mh" != *example.org ]] || old_mh=""
    mam_host=$HTTPS_OPT
    mam_host=${mam_host:-$old_mh}
    is_host "$mam_host" || die "nom HTTPS de Theia inconnu : relancer avec --https NOM (ex. --https mam.lan), nom pointant vers ce serveur."
    # Grafana : option > valeur précédente (sauf exemple ou dérivée de l'ancien nom) > grafana.NOM.
    gf_host=$GRAFANA_HOST_OPT
    if [ -z "$gf_host" ]; then
      if is_host "$old_gh" && [[ "$old_gh" != *example.org ]] && [ "$old_gh" != "grafana.$old_mh" ]; then gf_host=$old_gh
      else gf_host=grafana.$mam_host; fi
    fi
    # Accès aussi par adresse IP : option ou réponse > choix précédent > auto (adresse du manager).
    local self_ip; self_ip=$(docker info --format '{{.Swarm.NodeAddr}}' 2>/dev/null || true)
    is_ip "$self_ip" || self_ip=$(detect_ip)
    case "$HTTPS_IP_OPT" in
      off) host_ips="" ;;
      auto) host_ips=$self_ip ;;
      ?*) host_ips=$HTTPS_IP_OPT ;;
      "") if [ "$ips_known" = 1 ]; then host_ips=$old_ips; else host_ips=$self_ip; fi ;;
    esac
    [ -z "$host_ips" ] || ip_list_ok "$host_ips" || die "adresse IP du manager introuvable : préciser --https-ip IP (ou --https-ip off)"
    file_set "$pe" MAM_HOST "$mam_host"; file_set "$pe" GRAFANA_HOST "$gf_host"
    file_set "$pe" GRAFANA_PUBLIC_URL "https://$gf_host"; file_set "$pe" MAM_HOST_IPS "$host_ips"
    ok "Theia : https://$mam_host ; Grafana : https://$gf_host (Traefik sur ce manager, ports 80 → 443)"
    if [ -n "$host_ips" ]; then ok "accès aussi par adresse IP : https://${host_ips//,/, https://} (Grafana : port 3000)"
    else ok "accès par le nom seulement (adresse IP : --https-ip auto)"; fi
    if ! docker service ls -q --filter name=mam_traefik 2>/dev/null | grep -q .; then
      local pt; for pt in 80 443; do
        ! { command -v ss >/dev/null && port_busy "$pt"; } || die "port $pt déjà utilisé sur ce serveur : Traefik ne pourra pas démarrer (ss -ltnp \"sport = :$pt\")."
      done
    fi
    if [ -n "$host_ips" ] && ! docker service ls -q --filter name=mam_traefik 2>/dev/null | grep -q . && command -v ss >/dev/null; then
      # 3000 : Grafana local de la pile (libéré par le passage en production) ; 8443 : tableau de bord de Traefik.
      if ! docker service ls -q --filter name=mam_grafana 2>/dev/null | grep -q . && port_busy 3000; then
        die "port 3000 déjà utilisé sur ce serveur : Grafana par adresse IP impossible (--https-ip off, ou libérer le port)."
      fi
      ! port_busy 8443 || die "port 8443 déjà utilisé sur ce serveur : tableau de bord Traefik par adresse IP impossible (--https-ip off, ou libérer le port)."
    fi
    local ip_mh; ip_mh=$(getent ahostsv4 "$mam_host" 2>/dev/null | awk 'NR==1 {print $1}' || true)
    if [ -z "$ip_mh" ]; then
      MANUAL+=("DNS : faire pointer $mam_host, $gf_host et traefik.$mam_host vers ce serveur (DNS local, ou /etc/hosts des postes : « ${self_ip:-<IP du manager>} $mam_host $gf_host traefik.$mam_host »)${host_ips:+ ; en attendant : https://${host_ips%%,*}}.")
    elif ! ip -4 -o addr show 2>/dev/null | awk '{split($4,a,"/"); print a[1]}' | grep -qxF "$ip_mh" && [ "$ip_mh" != 127.0.0.1 ]; then
      warn "$mam_host résout vers $ip_mh, qui n'est pas une adresse de ce serveur (Traefik écoute ici)."
    fi
    # Vérifications locales : Traefik interrogé sur ce serveur sous le nom servi. Lien local (127.0.0.1) : le
    # certificat (auto-signé le plus souvent) n'y est pas vérifié ; scripts/swarm.sh verify le vérifie, lui.
    app_url=https://$mam_host
    APP_CURL=(-k --resolve "$mam_host:443:127.0.0.1" --resolve "$gf_host:443:127.0.0.1")
    PROD_GRAFANA_HOST=$gf_host
    local hip; for hip in ${host_ips//,/ }; do verify_urls+=("https://$hip"); done
  fi
  # Données Compose en service : la migration (sauvegarde, arrêt) est une décision explicite, jamais automatique.
  # Le service de montage (SMB / NFS) d'un nœud Swarm tourne lui aussi avec Compose, dans le projet « mam »
  # (deploy/swarm/node/storage-mounter.yml) : seul, il n'est pas une pile Compose à migrer.
  local compose_up
  compose_up=$(docker ps --filter label=com.docker.compose.project=mam --format '{{.Label "com.docker.compose.service"}}')
  if grep -qvxE '(storage-)?mounter|' <<< "$compose_up"; then
    die "la pile Compose « mam » tourne encore. Migration (docs/deployment.md, « Migrer depuis Compose ») : scripts/backup.sh --with-media, \
puis docker compose down (sans -v : volumes conservés), puis relancer scripts/install.sh --swarm (secrets repris du .env)."
  fi
  # Administrateur Grafana : demandé AVANT tout le reste (adhésion, images, déploiement), comme en Compose. Mot de passe
  # dans $GF_SECRET (repris par « swarm.sh secrets »), jamais en argument ni dans la sortie. Grafana n'applique le
  # compte qu'à sa première initialisation : un changement sur une installation existante est appliqué après le
  # déploiement (mot de passe par « grafana cli », nom par son API).
  local gf_user gf_change=0; gf_user=$(grep -h '^GRAFANA_ADMIN_USER=' "$env_file" 2>/dev/null | cut -d= -f2- || true)
  GF_SWARM_APPLY=0 GF_SWARM_OLD_USER=${gf_user:-admin}
  if [ "$WITH_MON" = 1 ]; then
    step "Administrateur Grafana"
    if ! docker secret inspect mam_grafana_admin_password >/dev/null 2>&1 && [ ! -s "$GF_SECRET" ]; then
      gf_change=1                                                      # première installation
    elif [ "$GF_RESET" = 1 ] || [ -n "$GF_PASS_FILE" ] || [ -n "$GF_USER_OPT" ]; then
      gf_change=1; GF_SWARM_APPLY=1
    elif [ -t 0 ] && [ "$YES" = 0 ]; then
      info "Grafana : administrateur « ${gf_user:-admin} » déjà défini."
      if confirm_soft "définir un nouveau nom ou mot de passe pour l'administrateur Grafana ?"; then gf_change=1; GF_SWARM_APPLY=1; fi
    fi
    if [ "$gf_change" = 1 ]; then
      if gf_ask "${GF_USER_OPT:-${gf_user:-admin}}"; then
        gf_user=$GF_NEW_USER; gf_write_secret "$GF_NEW_PASS"; GF_NEW_PASS=
        ok "administrateur Grafana : $gf_user (mot de passe saisi, non affiché)"
      else
        gf_user=${GF_USER_OPT:-${gf_user:-admin}}; gf_write_secret "$(rand_secret)"
        ok "administrateur Grafana : $gf_user, mot de passe aléatoire (sans terminal ; lisible dans $GF_SECRET)"
      fi
      [ "$GF_SWARM_APPLY" = 0 ] || info "appliqué à Grafana après le déploiement."
    else
      ok "administrateur Grafana « ${gf_user:-admin} » conservé (changer : --reset-grafana-credentials)"
    fi
  fi
  # Tableau de bord Traefik (production) : demandé comme Grafana, appliqué juste avant le déploiement.
  local tf_user="" tf_change=0 tf_secret=""
  if [ "$deploy_env" = prod ]; then
    step "Tableau de bord Traefik"
    tf_user=$(grep -h '^TRAEFIK_DASHBOARD_USER=' "$pe" deploy/swarm/prod.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)
    tf_secret=$(grep -h '^MAM_SECRET_TRAEFIK_USERS=' deploy/swarm/prod.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)
    if ! docker secret inspect "${tf_secret:-mam_traefik_users}" >/dev/null 2>&1 && [ ! -s "$TF_SECRET" ]; then
      tf_change=1                                                      # première installation en production
    elif [ "$TF_RESET" = 1 ] || [ -n "$TF_PASS_FILE" ] || [ -n "$TF_USER_OPT" ]; then
      tf_change=1
    elif [ -t 0 ] && [ "$YES" = 0 ]; then
      info "Traefik : utilisateur « ${tf_user:-admin} » du tableau de bord déjà défini."
      if confirm_soft "définir un nouveau nom ou mot de passe pour le tableau de bord Traefik ?"; then tf_change=1; fi
    fi
    if [ "$tf_change" = 1 ]; then
      if cred_ask "de l'utilisateur du tableau de bord Traefik" "${TF_USER_OPT:-${tf_user:-admin}}" "$TF_USER_OPT" \
           "$TF_PASS_FILE" --traefik-password-file; then
        tf_user=$CRED_USER; tf_write_secret "$CRED_PASS"; CRED_PASS=
        ok "tableau de bord Traefik : $tf_user (mot de passe saisi, non affiché)"
      else
        tf_user=${TF_USER_OPT:-${tf_user:-admin}}; tf_write_secret "$(rand_secret)"
        ok "tableau de bord Traefik : $tf_user, mot de passe aléatoire (sans terminal ; lisible dans $TF_SECRET)"
      fi
      info "appliqué au déploiement."
    else
      ok "tableau de bord Traefik « ${tf_user:-admin} » conservé (changer : --reset-traefik-credentials)"
    fi
  fi
  # Placement : « data » (PostgreSQL, MinIO…), « app » (API, indexer, search-sync), « media » (FFmpeg : un ou plusieurs
  # nœuds), « ingest » (ingest SRT et proxys en direct : un nœud media).
  local data app media ingest self wlist
  self=$(docker node inspect self --format '{{.Description.Hostname}}')
  wlist=$(grep -h '^MAM_WORKERS=' "$env_file" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)
  [ -z "$WORKER_OPT" ] || wlist="${WORKERS[*]}"
  local wcpus="" wmem=""
  if [ -n "$WORKER_OPT" ]; then
    local w wnode wnodes=() c g wgid="" first=1
    for w in "${WORKERS[@]}"; do
      if [ $first = 1 ]; then step "Worker $w (transcodage FFmpeg, ingest SRT)"; else step "Worker $w (transcodage FFmpeg)"; fi
      wnode=$("$sw" join "$w" | tail -n1) || die "rattachement du worker $w en échec (voir ci-dessus)"
      if [ $first = 1 ]; then "$sw" label "$wnode" ingest >/dev/null; ok "worker « $wnode » dans le cluster : FFmpeg et ingest (media, ingest)"
      else "$sw" unlabel "$wnode" ingest >/dev/null; ok "worker « $wnode » dans le cluster : FFmpeg (media)"; fi
      wnodes+=("$wnode")
      # CPU par conteneur FFmpeg : un seul réglage pour tous les workers → calculé sur le plus petit.
      c=$(wsh_to "$w" nproc 2>/dev/null || true)
      if [[ "$c" =~ ^[0-9]+$ ]]; then { [ -z "$wcpus" ] || [ "$c" -lt "$wcpus" ]; } && wcpus=$c; fi
      [ $first = 1 ] && wmem=$(wsh "awk '/MemTotal/ {print int(\$2/1024)}' /proc/meminfo" 2>/dev/null || true)
      # Groupe du socket Docker du worker : le lanceur FFmpeg (seul service à l'utiliser) tourne sur les workers,
      # jamais sur le manager, dont le groupe « docker » peut porter un autre numéro (Permission denied sinon).
      g=$(wsh_to "$w" "stat -c %g /var/run/docker.sock" 2>/dev/null || true)
      [[ "$g" =~ ^[0-9]+$ ]] || die "$w : groupe du socket Docker illisible (stat -c %g /var/run/docker.sock)"
      if [ -z "$wgid" ]; then wgid=$g
      elif [ "$g" != "$wgid" ]; then
        die "groupe du socket Docker différent selon les workers ($wgid, $g sur $w) : le lanceur FFmpeg n'a qu'un groupe. Aligner (sur $w : sudo groupmod -g $wgid docker && sudo systemctl restart docker), puis relancer."
      fi
      first=0
    done
    if [ "$wgid" != "$SOCK_GID" ]; then ok "lanceur FFmpeg : groupe du socket Docker des workers ($wgid ; manager : $SOCK_GID)"; fi
    SOCK_GID=$wgid
    "$sw" label "$self" data app >/dev/null
    if docker node inspect self --format '{{json .Spec.Labels}}' | grep -qE '"mam\.(media|ingest)":"true"'; then
      # FFmpeg et l'ingest quittent le manager : leurs volumes locaux (travail FFmpeg, enregistrements d'ingest en
      # attente d'envoi) restent sur le manager. Les jobs sont repris par la file ; un enregistrement en cours est perdu.
      printf '\n  Le transcodage (conteneurs FFmpeg) et l'\''ingest SRT vont passer de ce serveur au(x) worker(s) %s.\n' "${wnodes[*]}"
      printf '  Un enregistrement SRT en cours serait interrompu ; les jobs FFmpeg en cours sont repris par la file.\n'
      confirm "Déplacer le transcodage et l'ingest sur le(s) worker(s) ?" || die "worker(s) rattaché(s) mais rien déplacé (refus) : relancer plus tard."
      "$sw" unlabel "$self" media ingest >/dev/null
    fi
    ok "manager « $self » : données, API et indexation (data, app) · FFmpeg sur ${wnodes[*]} · ingest SRT sur ${wnodes[0]}"
    [ -z "$wcpus" ] || info "workers : $wcpus CPU au moins (capacité FFmpeg calculée sur le plus petit worker)"
  fi
  data=$(docker node ls -q --filter node.label=mam.data=true 2>/dev/null | grep -c . || true)
  app=$(docker node ls -q --filter node.label=mam.app=true 2>/dev/null | grep -c . || true)
  media=$(docker node ls -q --filter node.label=mam.media=true 2>/dev/null | grep -c . || true)
  ingest=$(docker node ls -q --filter node.label=mam.ingest=true 2>/dev/null | grep -c . || true)
  if [ "${data:-0}" = 0 ] || [ "${app:-0}" = 0 ] || [ "${media:-0}" = 0 ]; then
    if [ "${SW_NODES:-0}" -le 1 ]; then
      "$sw" label "$self" data app media ingest
      ok "nœud unique étiqueté data, app, media et ingest"; ingest=1
    else
      die "cluster de $SW_NODES nœuds sans étiquettes complètes : relancer avec --worker USER@HÔTE (un --worker par worker) ;
  sinon étiqueter à la main puis relancer :
  scripts/swarm.sh label <NŒUD_DONNÉES> data app ; scripts/swarm.sh label <NŒUD_FFMPEG> media [ingest]
  (nœuds : $(docker node ls --format '{{.Hostname}}' | tr '\n' ' '))"
    fi
  else ok "étiquettes de placement présentes (data : $data, app : $app, media : $media, ingest : $ingest)"; fi
  if [ "${ingest:-0}" = 0 ] && [ "${media:-0}" = 1 ]; then
    # Installation antérieure à l'étiquette « ingest » : l'ingest restait sur l'unique nœud media.
    local m; m=$(docker node ls --filter node.label=mam.media=true --format '{{.Hostname}}')
    "$sw" label "$m" ingest >/dev/null; ingest=1
    ok "ingest SRT : nœud « $m » (étiquette mam.ingest ajoutée, placement inchangé)"
  fi
  [ "${ingest:-0}" = 1 ] || die "$ingest nœuds étiquetés ingest : un seul attendu, porteur aussi de media (scripts/swarm.sh unlabel <NŒUD> ingest)"
  [ -f deploy/swarm/mam.env ] || { cp deploy/swarm/mam.env.example deploy/swarm/mam.env; ok "deploy/swarm/mam.env créé (réglages non secrets)"; }
  apply_settings deploy/swarm/mam.env
  # Swagger (/docs) et adresse SRT annoncée : option ou réponse aux questions du lancement.
  file_set deploy/swarm/mam.env API_DOCS_ENABLED "$([ "$WITH_SWAGGER" = 1 ] && echo true || echo false)"
  if [ -n "$PUBLIC_HOST" ]; then file_set deploy/swarm/mam.env INGEST_PUBLIC_HOST "$PUBLIC_HOST"
  elif [ "$PUBLIC_HOST_CLEAR" = 1 ]; then file_set deploy/swarm/mam.env INGEST_PUBLIC_HOST ""; fi
  # Workers : les ports SRT sont publiés sur le premier worker ; adresse affichée aux émetteurs = la sienne
  # (--public-host l'emporte ; une valeur déjà renseignée dans mam.env est conservée).
  if [ -n "$WORKER_OPT" ] && grep -q '^INGEST_PUBLIC_HOST=$' deploy/swarm/mam.env; then
    local pub=${PUBLIC_HOST:-${WORKER_OPT#*@}}
    if ! is_ip "$pub" && [ -z "$PUBLIC_HOST" ]; then pub=$(wsh "hostname -I" 2>/dev/null | awk '{print $1}'); fi
    if [ -n "$pub" ]; then sed -i "s|^INGEST_PUBLIC_HOST=$|INGEST_PUBLIC_HOST=$pub|" deploy/swarm/mam.env
      ok "ingest SRT : adresse annoncée aux émetteurs $pub (worker)"; fi
  fi
  # Ingest MXL, comme en Compose : option > choix mémorisé (réglages du cluster, sinon .env d'une installation Compose
  # migrée) > défaut : activé avec /dev/shm/mxl. L'ingest MXL lit le domaine du nœud de l'ingest (ce nœud, ou le
  # premier worker) ; l'api, où qu'elle soit, lit le catalogue publié par l'ingest (deploy/swarm/stack.mxl.yml).
  local mxl_mem mxl_dom mxl_skip="" mxl_min=${MXL_MIN_FREE_GB:-10}
  [[ "$mxl_min" =~ ^[0-9]+$ ]] || die "MXL_MIN_FREE_GB : nombre de Go attendu."
  mxl_mem=$(grep -h '^MAM_INSTALL_MXL=' "$env_file" 2>/dev/null | tail -n1 | cut -d= -f2- || true)
  [ -n "$mxl_mem" ] || mxl_mem=$(env_get MAM_INSTALL_MXL)
  mxl_dom=${MXL_OPT:-${mxl_mem:-${MAM_INSTALL_MXL_DEFAULT:-/dev/shm/mxl}}}
  if [ "$mxl_dom" != off ] && [ "${FREE_GB:-0}" -lt "$mxl_min" ] && ! docker image inspect mam-ingest-mxl:latest >/dev/null 2>&1 \
     && [ -z "$(docker images -q mam-media-mxl 2>/dev/null)" ]; then
    mxl_skip="${FREE_GB:-?} Go libres sous $DOCKER_ROOT, $mxl_min Go nécessaires pour construire l'image MXL"; mxl_dom=off
  fi
  [ "$mxl_dom" = off ] || [[ "$mxl_dom" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MAM_INSTALL_MXL invalide : chemin absolu attendu."
  # Réglages du cluster : réplicas, capacité, port (lus par scripts/swarm.sh après local.env).
  # Relance : ce qui n'est pas redonné (option ou réponse) reprend la valeur précédente de ce fichier, validée ; il est
  # sourcé par swarm.sh, donc une valeur inattendue est ignorée (défaut), jamais recopiée.
  declare -A PREV=(); local k v
  while IFS='=' read -r k v; do PREV[$k]=$v; done < <(grep -E '^[A-Z][A-Z0-9_]*=' "$env_file" 2>/dev/null || true)
  prev() { [[ "${PREV[$1]:-}" =~ $2 ]] && printf '%s' "${PREV[$1]}"; return 0; }   # prev CLÉ MOTIF
  REPLICAS_OPT=${REPLICAS_OPT:-$(prev API_REPLICAS '^[1-8]$')}
  WORKER_REPLICAS_OPT=${WORKER_REPLICAS_OPT:-$(prev INDEXER_REPLICAS '^[1-4]$')}
  FFMPEG_MAX=${FFMPEG_MAX:-$(prev FFMPEG_MAX_CONTAINERS '^[1-9][0-9]?$')}
  local workers=${API_WORKERS_OPT:-$(prev API_WORKERS '^([1-9]|1[0-6])$')} amem
  workers=${workers:-2}
  if [ -n "$API_MEMORY_OPT" ]; then amem=$API_MEMORY_OPT
  elif [ -z "$API_WORKERS_OPT" ] && [ -n "$(prev API_MEMORY '^[0-9]{1,6}[mg]$')" ]; then amem=${PREV[API_MEMORY]}
  else amem=$(( workers * 512 > 1024 ? workers * 512 : 1024 ))m; fi
  {
    echo "# Écrit par scripts/install.sh --swarm ($(date -u +%F)) ; relancer le script pour modifier."
    # Option ou réponse > valeur précédente > défaut.
    v=${MAM_ENV_OPT:-$(prev MAM_ENV '^[a-z][a-z0-9-]{0,30}$')}; echo "MAM_ENV=${v:-production}"
    v=${API_PORT:-$(prev MAM_HTTP_PORT '^[0-9]{1,5}$')}; echo "MAM_HTTP_PORT=${v:-8000}"
    # Adresse de rappel des workflows en HTTP direct (production : https://MAM_HOST, stack.prod.yml) : valeur
    # précédente, sinon http://IP du manager:port.
    local pu; pu=$(prev MAM_PUBLIC_URL '^https?://[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$')
    if [ -z "$pu" ]; then
      pu=$(docker info --format '{{.Swarm.NodeAddr}}' 2>/dev/null || true)
      is_ip "$pu" || pu=$(detect_ip)
      pu=http://${pu:-localhost}:${v:-8000}
    fi
    echo "MAM_PUBLIC_URL=$pu"
    v=${STORAGE_ROOT:-$(prev MAM_STORAGE_ROOT '^/[A-Za-z0-9._/-]+$')}; echo "MAM_STORAGE_ROOT=${v:-/srv/mam/storages}"
    [ -z "$MINIO_DIR" ] || echo "MINIO_DATA_DIR=$MINIO_DIR"   # médias MinIO sur le nœud data (vide : volume Docker)
    echo "DOCKER_GID=$SOCK_GID"
    [ -z "$wlist" ] || echo "MAM_WORKERS=\"$wlist\""
    [ -z "$gf_user" ] || echo "GRAFANA_ADMIN_USER=$gf_user"
    # Réplique PostgreSQL sur le premier worker : réponse > valeur précédente > deploy/swarm/mam.env (auto).
    v=${PG_REPLICA_ANSWER:-$(prev POSTGRES_REPLICA '^(auto|off)$')}; [ -z "$v" ] || echo "POSTGRES_REPLICA=$v"
    echo "API_REPLICAS=${REPLICAS_OPT:-2}"
    echo "INDEXER_REPLICAS=${WORKER_REPLICAS_OPT:-1}"
    echo "TRANSCODER_REPLICAS=${WORKER_REPLICAS_OPT:-1}"
    echo "API_WORKERS=$workers"
    echo "API_MEMORY=${amem,,}"
    echo "FFMPEG_MAX_CONTAINERS=${FFMPEG_MAX:-4}"
    # Places GPU (NVENC) de chaque nœud FFmpeg, en plus des places CPU : option ou réponse > valeur précédente > auto.
    v=${FFMPEG_GPU_MAX:-$(prev FFMPEG_MAX_GPU_CONTAINERS '^([0-9]|10)$')}
    echo "FFMPEG_MAX_GPU_CONTAINERS=$(gpu_places "${v:-auto}")"
    # CPU par conteneur FFmpeg : calculés sur le nœud media (le plus petit worker s'il y en a ; sinon --ffmpeg-cpus N).
    local fmode; fmode=$(choice "${FFMPEG_CPUS_OPT:-$(prev MAM_INSTALL_FFMPEG_CPUS '^(auto|[0-9]{1,2}(\.[05])?)$')}" MAM_INSTALL_FFMPEG_CPUS auto)
    echo "MAM_INSTALL_FFMPEG_CPUS=$fmode"
    # Plusieurs workers : chacun porte sa part des places du cluster (arrondie au-dessus).
    local nw=${#WORKERS[@]}; [ "$nw" -ge 1 ] || nw=1
    if [ "$fmode" = auto ]; then echo "FFMPEG_CONTAINER_CPUS=$(CPUS=${wcpus:-$CPUS} ffmpeg_cpus_auto $(( (${FFMPEG_MAX:-4} + nw - 1) / nw )))"
    else echo "FFMPEG_CONTAINER_CPUS=$fmode"; fi
    [ "$GPU_MODE" = off ] && { echo "FFMPEG_NVENC=off"; echo "FFMPEG_OPENCL=off"; echo "FFMPEG_WHISPER_GPU=off"; }
    if [ -n "$ES_HEAP_OPT" ]; then local h; h=$(size_mb "$ES_HEAP_OPT")
      echo "ES_JAVA_OPTS=\"-Xms${h}m -Xmx${h}m\""; echo "ES_MEMORY=$((h * 2 > h + 1536 ? h * 2 : h + 1536))m"
    elif [ -n "$(prev ES_JAVA_OPTS '^"-Xms[0-9]+m -Xmx[0-9]+m"$')" ] && [ -n "$(prev ES_MEMORY '^[0-9]+[mMgG]$')" ]; then
      echo "ES_JAVA_OPTS=${PREV[ES_JAVA_OPTS]}"; echo "ES_MEMORY=${PREV[ES_MEMORY]}"; fi
    if [ -n "$PG_MEMORY_OPT" ]; then local pm; pm=$(size_mb "$PG_MEMORY_OPT")
      echo "POSTGRES_MEMORY=${pm}m"; echo "POSTGRES_SHARED_BUFFERS=$((pm / 4))MB"; echo "POSTGRES_EFFECTIVE_CACHE_SIZE=$((pm * 3 / 4))MB"
    else for k in POSTGRES_MEMORY POSTGRES_SHARED_BUFFERS POSTGRES_EFFECTIVE_CACHE_SIZE; do
        v=$(prev "$k" '^[0-9]+(m|MB)$'); [ -z "$v" ] || echo "$k=$v"; done; fi
    if [ -n "$MINIO_MEMORY_OPT" ]; then echo "MINIO_MEMORY=${MINIO_MEMORY_OPT,,}"
    else v=$(prev MINIO_MEMORY '^[0-9]{1,6}[mg]$'); [ -z "$v" ] || echo "MINIO_MEMORY=$v"; fi
    # Ressources par service : option ou réponse, sinon valeur précédente ; prioritaires sur local.env.
    local s
    for s in "${RESOURCES[@]}"; do
      k=${s%%|*}; v=${RES_OPT[$k]:-${PREV[$k]:-}}
      if [ -n "$v" ] && res_ok "$k" "$v"; then echo "$k=$v"; fi
    done
    # Choix MXL mémorisé (--no-mxl : off ; --mxl-domain : chemin ; vide : défaut) ; domaine actif lu par swarm.sh.
    echo "MAM_INSTALL_MXL=${MXL_OPT:-$mxl_mem}"
    echo "MAM_INSTALL_DEPLOY=$deploy_env"
    echo "MAM_INSTALL_LOGS=$WITH_LOGS"; echo "MAM_INSTALL_MONITORING=$WITH_MON"   # composants : choix mémorisés
    echo "MAM_INSTALL_SWAGGER=$WITH_SWAGGER"; echo "MAM_INSTALL_GPU=$GPU_MODE"   # local (HTTP direct) ou prod (HTTPS par Traefik) : choix mémorisé
    [ "$mxl_dom" = off ] || echo "MXL_DOMAIN=$mxl_dom"
  } > "$env_file"
  ok "réglages du cluster : $env_file (API ${REPLICAS_OPT:-2} réplica(s) × $workers processus, workers ${WORKER_REPLICAS_OPT:-1}, FFmpeg ≤ ${FFMPEG_MAX:-4})"
  # Connexions PostgreSQL au pire (chaque processus à DB_POOL_SIZE + DB_MAX_OVERFLOW) face à max_connections.
  local pp maxc procs
  mamenv_num() { grep -h "^$1=" deploy/swarm/mam.env 2>/dev/null | tail -n1 | cut -d= -f2- | grep -E '^[0-9]+$' || echo "$2"; }
  pp=$(( $(mamenv_num DB_POOL_SIZE 5) + $(mamenv_num DB_MAX_OVERFLOW 10) )); maxc=$(mamenv_num POSTGRES_MAX_CONNECTIONS 200)
  procs=$(( ${REPLICAS_OPT:-2} * workers + 2 * ${WORKER_REPLICAS_OPT:-1} + ${#WORKERS[@]} + 4 ))
  if [ $(( procs * pp )) -gt "$maxc" ]; then
    warn "PostgreSQL : jusqu'à $(( procs * pp )) connexions en pointe ($procs processus × $pp) pour max_connections=$maxc. Augmenter POSTGRES_MAX_CONNECTIONS ou réduire DB_MAX_OVERFLOW dans deploy/swarm/mam.env (docs/configuration.md)."
  fi
  if [ -n "$mxl_skip" ]; then warn "MXL non activé : $mxl_skip."
  elif [ "$mxl_dom" = off ]; then ok "MXL non (--no-mxl)"
  else ok "MXL oui (domaine $mxl_dom sur le nœud de l'ingest$([ -n "$wlist" ] && echo " : ${wlist%% *}, où doivent tourner les applications MXL") ; première construction de l'image : 20 à 40 min)"
    info "MXL : fichiers du domaine lisibles par l'utilisateur 10001 (droits, groupe ou umask de l'application qui écrit les flux) ; encodage à la réception : INGEST_CPUS 4 par défaut."
  fi
  if [ "$GPU_MODE" != off ] && [ -n "$wlist" ]; then
    step "GPU des workers (NVENC et décodage NVDEC, contrôle PAD OpenCL, transcription Whisper)"
    for w in $wlist; do worker_gpu "$w"; done
  fi
  if [ "$BUILD" = 1 ]; then step "Images (scripts/swarm.sh build)"; "$sw" build || die "construction des images en échec"; fi
  step "Secrets Swarm"
  # Fichiers de nœud de storage-mounter (database_url, mounter_token, jeton des montages) : sans droit d'écriture sur
  # leur dossier, les secrets Swarm étaient créés sans eux et le montage SMB/NFS ne démarrait jamais. Le dossier est
  # donné une fois (sudo) à l'utilisateur qui lance l'installation (membre du groupe docker, donc déjà équivalent root).
  local nsd=${MAM_NODE_SECRETS:-/etc/mam/secrets}
  if ! { mkdir -p "$nsd" 2>/dev/null && [ -w "$nsd" ] && [ -x "$nsd" ]; }; then
    [ "$(id -u)" != 0 ] && command -v sudo >/dev/null || die "$nsd non inscriptible (droits : sudo -E scripts/install.sh --swarm)"
    info "dossier des secrets de nœud $nsd : création avec sudo (propriétaire $(id -un), 0700)"
    sudo install -d -m 700 -o "$(id -un)" -g "$(id -gn)" "$nsd" && sudo chown "$(id -un):$(id -gn)" "$nsd" && sudo chmod 700 "$nsd" \
      && { [ "$(dirname "$nsd")" != /etc/mam ] || sudo chmod 755 /etc/mam; } \
      || die "$nsd non créé : sudo install -d -m 700 -o $(id -un) $nsd (ou sudo -E scripts/install.sh --swarm)"
    ok "dossier des secrets de nœud prêt : $nsd"
  fi
  # Installation Compose antérieure : mêmes secrets que ses données (volumes mam_* repris tels quels).
  if [ -f "$ENV_FILE" ]; then "$sw" secrets --from-env "$ENV_FILE"; else "$sw" secrets; fi \
    || die "création des secrets en échec (droits : sudo -E scripts/install.sh --swarm)"
  if [ "$deploy_env" = prod ] && [ -n "$TLS_CERT_OPT" ]; then
    step "Certificat HTTPS fourni"
    "$sw" tls "$TLS_CERT_OPT" "$TLS_KEY_OPT" || die "certificat refusé (voir ci-dessus)"
  fi
  if [ "$tf_change" = 1 ]; then
    "$sw" dashboard-password --user "$tf_user" --keep || die "identifiants du tableau de bord Traefik non enregistrés (voir ci-dessus)"
  fi
  if [ "$START" = 0 ]; then printf '\nConfiguration Swarm prête (--no-start) : scripts/swarm.sh deploy %s\n' "$deploy_env"; exit 0; fi
  local args=(); [ "$WITH_LOGS" = 0 ] && args+=(--no-logs); [ "$WITH_MON" = 0 ] && args+=(--no-monitoring)
  step "Déploiement de la pile « mam » ($([ "$deploy_env" = prod ] && echo "production, HTTPS par Traefik" || echo "HTTP direct"))"
  "$sw" deploy "$deploy_env" "${args[@]}" || die "déploiement en échec (cause et remède ci-dessus ; état : scripts/swarm.sh status)"
  [ "$GF_SWARM_APPLY" = 0 ] || gf_swarm_apply "$gf_user"
  # Services de montage SMB/NFS (principal et workers) : démarrés par « swarm.sh deploy » (ensure_mounters), contrôlés
  # par « swarm.sh verify » ci-dessous.
  local w
  if [ "$WITH_MON" = 1 ] || [ "$WITH_LOGS" = 1 ]; then "$sw" setup || warn "comptes de supervision non créés : scripts/swarm.sh setup"; fi
  step "Vérification"
  "$sw" verify "$app_url" "${verify_urls[@]}" || warn "vérification incomplète : scripts/swarm.sh status"
  # GPU : essai réel par le lanceur FFmpeg de chaque worker (comme en Compose : conteneur de job + h264_nvenc / OpenCL).
  if [ "$GPU_MODE" != off ] && [ -n "$wlist" ]; then
    local r gw
    for w in $wlist; do
      gw=0; [[ " ${WORKER_GPU_READY[*]} " == *" $w "* ]] && gw=1
      r=$(swarm_gpu_check "$w" nvenc)
      case "$r" in
        OUI*) ok "$w : transcodage GPU vérifié (encodage d'essai h264_nvenc dans un conteneur de job ; décodage NVDEC des sources 4:2:0)" ;;
        *) if [ $gw = 1 ]; then warn "$w : GPU configuré mais NVENC inutilisable dans les conteneurs de job : ${r#NON } — transcodage CPU."
           else ok "$w : transcodage CPU : ${r#NON }"; fi ;;
      esac
      r=$(swarm_gpu_check "$w" opencl)
      case "$r" in
        OUI*) ok "$w : contrôle PAD sur GPU vérifié (analyse EBU R 103 d'essai OpenCL)" ;;
        *) if [ $gw = 1 ]; then warn "$w : GPU configuré mais OpenCL inutilisable dans les conteneurs de job : ${r#NON } — contrôle PAD sur CPU."
           else ok "$w : contrôle PAD (EBU R 103) sur CPU : ${r#NON }"; fi ;;
      esac
      r=$(swarm_gpu_check "$w" cuda)
      case "$r" in
        OUI*) ok "$w : transcription Whisper sur GPU vérifiée (transcription d'essai CUDA dans un conteneur de job)" ;;
        *) warn "$w : transcription Whisper indisponible, GPU NVIDIA obligatoire : ${r#NON }" ;;
      esac
    done
  fi
  local setup_st ip code pub_url
  ip=$(detect_ip)
  if [ "$deploy_env" = prod ]; then
    pub_url=https://$mam_host
    printf '\nTheia en mode Swarm (production) : %s (HTTPS par Traefik sur ce manager ; HTTP redirigé), %s réplica(s) de l'\''API.\n' "$pub_url" "${REPLICAS_OPT:-2}"
    [ -z "$host_ips" ] || printf '  Aussi par adresse IP : https://%s (Grafana : https://%s:3000 ; Traefik : https://%s:8443).\n' "${host_ips%%,*}" "${host_ips%%,*}" "${host_ips%%,*}"
    printf '  Tableau de bord Traefik : https://traefik.%s (Paramètres → Outils), utilisateur « %s » ; mot de passe : cat %s/%s (changer : --reset-traefik-credentials)\n' "$mam_host" "${tf_user:-admin}" "$PWD" "$TF_SECRET"
    if [ -s secrets/tls/ca.pem ] && docker secret ls --filter label=mam.tls=self-signed -q 2>/dev/null | grep -q .; then
      printf '  Certificat auto-signé : importer %s/secrets/tls/ca.pem comme autorité de confiance sur les postes (navigateurs ; OBS ou vMix en RTMPS).\n' "$PWD"
    fi
    printf '  Panneaux Premiere Pro et After Effects : Mon compte (docs/ingest.md) ; ces postes doivent reconnaître le certificat de Theia.\n'
    printf '  Pare-feu : ouvrir 80/tcp et 443/tcp%s de ce serveur aux utilisateurs (scripts/firewall.sh --https).\n' "${host_ips:+, 3000/tcp et 8443/tcp}"
  else
    pub_url=http://${ip:-<IP du manager>}:${API_PORT:-8000}
    printf '\nTheia en mode Swarm : http://<IP du manager>:%s (port publié sur le(s) nœud(s) mam.app, %s réplica(s) de l'\''API au plus).\n' "${API_PORT:-8000}" "${REPLICAS_OPT:-2}"
  fi
  # Premier démarrage : page /setup et code d'installation (même affichage qu'en Compose, conteneur api de ce nœud).
  setup_st=$(curl -fsS -m 10 "${APP_CURL[@]}" "$app_url/setup/status" 2>/dev/null || echo '{}')
  if [[ "$setup_st" == *'"needs_setup":true'* ]]; then
    printf '  → Premier démarrage : ouvrir %s/#/setup pour créer le compte administrateur.\n' "$pub_url"
    printf "    (page disponible uniquement tant qu'aucun administrateur n'existe ; aucun mot de passe par défaut)\n"
    code=$("$sw" setup-code 2>/dev/null || true)
    if [ -n "$code" ]; then printf "    Code d'installation à saisir sur cette page : %s\n" "$code"
    else printf "    Code d'installation : scripts/swarm.sh setup-code (sur un nœud qui exécute mam_api)\n"; fi
  fi
  if [ "$WITH_MON" = 1 ]; then
    local gf_url='http://<IP du manager>:3000'; [ "$deploy_env" != prod ] || gf_url=https://$gf_host
    if [ -s "$GF_SECRET" ]; then printf 'Grafana : %s, administrateur « %s » ; mot de passe : sudo cat %s/%s\n' "$gf_url" "${gf_user:-admin}" "$PWD" "$GF_SECRET"
    else printf 'Grafana : %s, administrateur « %s » ; mot de passe inconnu : relancer avec --reset-grafana-credentials\n' "$gf_url" "${gf_user:-admin}"; fi
  fi
  [ -z "$wlist" ] || printf 'API et données sur %s ; FFmpeg sur %s ; ingest SRT sur %s (ports SRT sur son IP). Limite FFmpeg du cluster : %s.\n' "$self" "$wlist" "${wlist%% *}" "${FFMPEG_MAX:-4}"
  if [ -n "$wlist" ] && [ "$(inst_get POSTGRES_REPLICA)" != off ]; then
    printf 'Base de données : réplique sur %s, qui prend le relais si PostgreSQL tombe en panne ; manager éteint : scripts/swarm.sh db-promote. État : scripts/swarm.sh db-status.\n' "${wlist%% *}"; fi
  MANUAL+=("Sauvegardes de la base : copie locale chaque nuit par défaut (/srv/DB_PGSQL/BACKUP) ; ajouter une destination ailleurs dans Paramètres → « Sauvegardes de la base ».")
  MANUAL+=("Alertes (panne de Theia, sauvegarde en échec, fichier abîmé…) : désactivées par défaut ; choisir courriel ou Matrix, puis les activer dans Paramètres → Notifications.")
  printf 'Réplicas : docker service scale mam_api=N (ou relancer avec --replicas N). Retour à Compose : scripts/swarm.sh rm, puis scripts/install.sh --compose.\n'
  if [ "${#MANUAL[@]}" -gt 0 ]; then printf '\nÀ faire :\n'; for m in "${MANUAL[@]}"; do printf '  - %s\n' "$m"; done; fi
  [ "${#WARNINGS[@]}" = 0 ] || printf '%d avertissement(s) ci-dessus.\n' "${#WARNINGS[@]}"
  exit 0
}
