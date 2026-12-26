# shellcheck shell=bash
# scripts/install.sh — questions posées au lancement (terminal, sans --yes ni --check).
# Chargé par scripts/install.sh, jamais lancé seul.

asking() { [ "$YES" = 0 ] && [ "$CHECK_ONLY" = 0 ] && [ -t 0 ]; }   # peut-on poser des questions ?

# --- Mode d'installation : PREMIÈRE question (terminal, sans --yes ni --check) ------------------------------------
# local : HTTP direct (Compose ou Swarm) ; production : HTTPS par Traefik (Docker Swarm), puis nom DNS et accès par
# adresse IP. Les réponses valent options (--no-https, --https NOM, --https-ip) ; une option donnée n'est pas demandée.
ask_mode() {
  asking && [ -z "$HTTPS_OPT" ] && [ "$MODE_OPT" != compose ] && [ -z "$GRAFANA_HOST_OPT$TLS_CERT_OPT$HTTPS_IP_OPT" ] || return 0
  local _prev _def _r _pe _mh _ips _ipdef _ip
  _prev=$(grep -h '^MAM_INSTALL_DEPLOY=' deploy/swarm/local.override.env 2>/dev/null | tail -n1 | cut -d= -f2- || true)
  _def=1; [ "$_prev" = prod ] && _def=2
  printf '\n\033[1mMode d'"'"'installation\033[0m\n'
  printf '  1) local       HTTP direct : http://IP:%s (Grafana : http://IP:3000) ; réseau de confiance, essais\n' "${API_PORT:-8000}"
  printf '  2) production  HTTPS par Traefik (Docker Swarm) : nom DNS, certificat, HTTP redirigé, réseau interne chiffré\n'
  while :; do
    _r=""; read -r -p "  ?     Choix [1/2] (Entrée : $_def) " _r || _r=""
    case "${_r:-$_def}" in 1|local) HTTPS_OPT=off; break ;; 2|prod*) HTTPS_OPT=prod; break ;; esac
    printf '  Réponse attendue : 1 ou 2.\n'
  done
  if [ "$HTTPS_OPT" = prod ]; then
    MODE_OPT=swarm
    _pe=deploy/swarm/production.env
    _mh=$(grep -m1 '^MAM_HOST=' "$_pe" 2>/dev/null | cut -d= -f2- || true); [[ "$_mh" != *example.org ]] || _mh=""
    while :; do
      _r=""; read -r -p "  ?     Nom DNS de Theia (ex. mam.lan ; doit pointer vers ce serveur)${_mh:+ (Entrée : $_mh)} " _r || _r=""
      _r=${_r:-$_mh}; is_host "$_r" && { HTTPS_OPT=$_r; break; }
      printf '  Nom DNS attendu, avec au moins un point (ex. mam.lan, theia.exemple.fr).\n'
    done
    # Accès aussi par adresse IP : défaut oui, sauf refus lors d'une exécution précédente (MAM_HOST_IPS vide).
    _ips=$(grep -m1 '^MAM_HOST_IPS=' "$_pe" 2>/dev/null | cut -d= -f2- || true)
    _ipdef=o; grep -qs '^MAM_HOST_IPS=$' "$_pe" && _ipdef=n
    _ip=${_ips:-$(detect_ip)}
    _r=""; read -r -p "  ?     Garder aussi l'accès par adresse IP (https://${_ip:-IP}, Grafana https://${_ip:-IP}:3000, Traefik :8443) ? [o/n] (Entrée : $_ipdef) " _r || _r=""
    if [[ "${_r:-$_ipdef}" =~ ^[oOyY] ]]; then HTTPS_IP_OPT=${_ips:-auto}; else HTTPS_IP_OPT=off; fi
  fi
}

# Avertissement au lancement (terminal, sans --yes ni --check) : configuration à vérifier avant de continuer.
ask_ready() {
  asking || return 0
  printf '\n\033[33mATTENTION\033[0m  Vérifiez la configuration avant d'"'"'installer :\n'
  if [ -f "$ENV_FILE" ]; then
    printf '  - %s existe : ses valeurs (ports, ressources, rétentions, secrets…) sont conservées et appliquées ;\n' "$ENV_FILE"
    printf '    le relire si besoin (scripts/install.sh --settings affiche les réglages principaux).\n'
  else
    printf '  - aucun %s : il sera créé depuis .env.example, avec des secrets aléatoires ;\n' "$ENV_FILE"
  fi
  printf '  - réglages proposés juste après, et options du script (scripts/install.sh --help) ;\n'
  printf '  - secrets : jamais en option ; rotation décrite dans docs/installation.md, « Secrets ».\n'
  if ! confirm_soft "La configuration est-elle correcte ? Continuer l'installation ?"; then
    printf '\nInstallation annulée : rien n'"'"'a été modifié. Relancer après vérification.\n'; exit 0
  fi
}

# --- Questions au lancement : composants, réseau, production ------------------------------------------
# Terminal, sans --yes ni --check : chaque groupe affiche les valeurs en place puis propose de les modifier (Entrée :
# valeur inchangée). Une option donnée en ligne de commande n'est pas redemandée ; une réponse vaut l'option (mêmes
# contrôles, même mémorisation). Les options restent utiles pour une exécution sans terminal (--yes). Le mode de
# déploiement (--swarm, --compose, --worker, --replicas, --worker-replicas) reste une décision passée en option.
inst_get() {   # inst_get CLÉ : valeur en place (.env, sinon réglages du cluster, sinon deploy/swarm/mam.env)
  local f v
  for f in "$ENV_FILE" deploy/swarm/local.override.env deploy/swarm/mam.env; do
    v=$(grep -m1 "^$1=" "$f" 2>/dev/null | cut -d= -f2- | tr -d '"') && [ -n "$v" ] && { printf '%s' "$v"; return; }
  done; return 0
}
ask_yn() {   # ask_yn "question" o|n → 0 si oui
  local r=""; read -r -p "  ?     $1 [o/n] (Entrée : $2) " r || r=""; [[ "${r:-$2}" =~ ^[oOyY] ]]; }
ask_val() {   # ask_val VARIABLE "question" VALEUR_ACTUELLE CONTRÔLE "valeur attendue" (Entrée : valeur actuelle)
  local r
  while :; do
    r=""; read -r -p "  ?     $2 [$3] : " r || die "saisie interrompue : rien n'a été modifié."; r=${r:-$3}
    "$4" "$r" && break; printf '  ..    valeur invalide : %s\n' "$5"
  done
  printf -v "$1" '%s' "$r"
}
on_off() { [ "$1" = 1 ] && echo oui || echo non; }
yn_def() { [ "$1" = 1 ] && echo o || echo n; }
ok_ip() { is_ip "$1"; }
ok_port() { is_port "$1"; }
ok_ports() { local a b; [[ "$1" =~ ^([0-9]{1,5})-([0-9]{1,5})$ ]] || return 1; a=$((10#${BASH_REMATCH[1]})) b=$((10#${BASH_REMATCH[2]}))
  is_port "$a" && is_port "$b" && [ "$a" -le "$b" ] && [ $((b - a)) -lt 64 ]; }
ok_pub() { [ "$1" = auto ] || [[ "$1" =~ ^[A-Za-z0-9.-]{1,253}$ ]]; }
ok_envname() { [[ "$1" =~ ^[a-z][a-z0-9-]{0,30}$ ]]; }
ok_dir() { [[ "$1" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] && [ "$1" != / ]; }
ok_host() { is_host "$1"; }
ok_file() { [ -n "$1" ] && [ -r "$1" ] && [ -f "$1" ]; }
ask_options() {
  asking || return 0
  local v cur logs mon swag gpu mxl port bind cbind ibind mosbind iports pub envn sroot gh pe=deploy/swarm/production.env
  local compose=1; [ "$MODE_OPT" = swarm ] && compose=0
  local prod=0; [ -n "$HTTPS_OPT" ] && [ "$HTTPS_OPT" != off ] && prod=1

  # 1. Composants (choix mémorisés)
  logs=${OPT_LOGS:-$(inst_get MAM_INSTALL_LOGS)}; logs=${logs:-1}
  mon=${OPT_MON:-$(inst_get MAM_INSTALL_MONITORING)}; mon=${mon:-1}; [ "$logs" = 1 ] || mon=0
  swag=${OPT_SWAGGER:-$(inst_get MAM_INSTALL_SWAGGER)}; swag=${swag:-1}
  gpu=${OPT_GPU:-$(inst_get MAM_INSTALL_GPU)}; gpu=${gpu:-auto}
  mxl=${MXL_OPT:-$(inst_get MAM_INSTALL_MXL)}; mxl=${mxl:-/dev/shm/mxl}
  printf '\n\033[1mComposants\033[0m\n'
  printf '  ..      logs (Loki, Alloy) : %s ; supervision (Grafana, Prometheus, Jaeger) : %s ; Swagger /docs : %s\n' \
    "$(on_off "$logs")" "$(on_off "$mon")" "$(on_off "$swag")"
  printf '  ..      GPU NVIDIA (NVENC, NVDEC, OpenCL, Whisper) : %s ; ingest MXL : %s\n' "$([ "$gpu" = off ] && echo non || echo "oui si présent")" \
    "$([ "$mxl" = off ] && echo non || echo "oui ($mxl)")"
  if confirm_soft "Modifier les composants ?"; then
    if [ -z "$OPT_LOGS" ]; then
      if ask_yn "Logs dans Grafana (Loki, Alloy) ?" "$(yn_def "$logs")"; then OPT_LOGS=1; else OPT_LOGS=0 OPT_MON=0; fi
    fi
    if [ -z "$OPT_MON" ] && [ "$OPT_LOGS" != 0 ]; then
      if ask_yn "Supervision (Grafana, Prometheus, Alertmanager, Jaeger) ?" "$(yn_def "$mon")"; then OPT_MON=1; else OPT_MON=0; fi
    fi
    if [ -z "$OPT_SWAGGER" ]; then
      if ask_yn "Documentation interactive de l'API (/docs) ?" "$(yn_def "$swag")"; then OPT_SWAGGER=1; else OPT_SWAGGER=0; fi
    fi
    if [ -z "$OPT_GPU" ]; then
      if ask_yn "Utiliser un GPU NVIDIA s'il est présent (sinon : CPU seulement) ?" "$([ "$gpu" = off ] && echo n || echo o)"; then OPT_GPU=auto; else OPT_GPU=off; fi
    fi
    if [ -z "$MXL_OPT" ]; then
      if ask_yn "Ingest MXL (1re construction de l'image : 20 à 40 min, 10 Go libres) ?" "$([ "$mxl" = off ] && echo n || echo o)"; then
        cur=$mxl; [ "$cur" != off ] || cur=/dev/shm/mxl
        ask_val MXL_OPT "Domaine MXL (dossier en mémoire)" "$cur" ok_dir "chemin absolu, ex. /dev/shm/mxl"
      else MXL_OPT=off; fi
    fi
  fi

  # 2. Réseau, ingest SRT, environnement
  port=${API_PORT:-$(inst_get MAM_API_PORT)}; port=${port:-$(inst_get MAM_HTTP_PORT)}; port=${port:-8000}
  bind=${API_BIND:-$(inst_get MAM_API_BIND)}; bind=${bind:-0.0.0.0}
  cbind=${CONSOLES_BIND_OPT:-$(inst_get CONSOLES_BIND)}; cbind=${cbind:-0.0.0.0}
  ibind=${INGEST_BIND_OPT:-$(inst_get INGEST_BIND)}; ibind=${ibind:-127.0.0.1}
  mosbind=${MOS_BIND_OPT:-$(inst_get MOS_BIND)}; mosbind=${mosbind:-127.0.0.1}
  iports=$INGEST_PORTS
  [ -n "$iports" ] || { v=$(inst_get INGEST_PORT_MIN); cur=$(inst_get INGEST_PORT_MAX); iports=${v:-9000}-${cur:-9003}; }
  pub=${PUBLIC_HOST:-$(inst_get INGEST_PUBLIC_HOST)}; pub=${pub:-auto}
  envn=${MAM_ENV_OPT:-$(inst_get MAM_ENV)}; envn=${envn:-production}
  sroot=${STORAGE_ROOT:-$(inst_get STORAGE_HOST_ROOT)}; sroot=${sroot:-$(inst_get MAM_STORAGE_ROOT)}; sroot=${sroot:-/srv/mam/storages}
  printf '\n\033[1mRéseau et environnement\033[0m\n'
  [ "$prod" = 1 ] || printf '  ..      port de l'"'"'interface : %s\n' "$port"
  [ "$compose" = 0 ] || printf '  ..      écoute (Compose) : interface %s, Grafana %s, SRT %s ports %s, rédaction (MOS) %s\n' "$bind" "$cbind" "$ibind" "$iports" "$mosbind"
  printf '  ..      adresse annoncée aux émetteurs SRT et RTMP : %s ; environnement des logs : %s ; montages SMB/NFS : %s\n' "$pub" "$envn" "$sroot"
  if confirm_soft "Modifier le réseau et l'environnement ?"; then
    if [ "$prod" = 0 ] && [ -z "$API_PORT" ]; then
      ask_val v "Port de l'interface et de l'API" "$port" ok_port "port 1 à 65535"; [ "$v" = "$port" ] || API_PORT=$v
    fi
    if [ "$compose" = 1 ]; then
      if [ -z "$API_BIND" ]; then
        ask_val v "Adresse d'écoute de l'interface (0.0.0.0 : réseau local ; 127.0.0.1 : ce serveur seul)" "$bind" ok_ip "adresse IPv4"
        [ "$v" = "$bind" ] || API_BIND=$v
      fi
      if [ -z "$CONSOLES_BIND_OPT" ]; then
        ask_val v "Adresse d'écoute de Grafana, port 3000 (127.0.0.1 : tunnel SSH)" "$cbind" ok_ip "adresse IPv4"
        [ "$v" = "$cbind" ] || CONSOLES_BIND_OPT=$v
      fi
      if [ -z "$INGEST_BIND_OPT" ]; then
        ask_val v "Adresse d'écoute SRT et RTMP (0.0.0.0 pour recevoir du réseau)" "$ibind" ok_ip "adresse IPv4"
        [ "$v" = "$ibind" ] || INGEST_BIND_OPT=$v
      fi
      if [ -z "$MOS_BIND_OPT" ]; then
        ask_val v "Adresse d'écoute pour le logiciel de rédaction, MOS (0.0.0.0 si vous en avez un)" "$mosbind" ok_ip "adresse IPv4"
        [ "$v" = "$mosbind" ] || MOS_BIND_OPT=$v
      fi
      if [ -z "$INGEST_PORTS" ]; then
        ask_val v "Ports UDP SRT (MIN-MAX, 64 au plus)" "$iports" ok_ports "MIN-MAX, ex. 9000-9003"
        if [ "$v" != "$iports" ]; then INGEST_PORTS=$v; IP_MIN=$((10#${v%-*})) IP_MAX=$((10#${v#*-})); fi
      fi
    fi
    if [ -z "$PUBLIC_HOST" ]; then
      ask_val v "Adresse annoncée aux émetteurs SRT et RTMP (IP ou nom ; auto : détection)" "$pub" ok_pub "IP, nom d'hôte ou auto"
      if [ "$v" = auto ]; then [ "$pub" = auto ] || PUBLIC_HOST_CLEAR=1; elif [ "$v" != "$pub" ]; then PUBLIC_HOST=$v; fi
    fi
    if [ -z "$MAM_ENV_OPT" ]; then
      ask_val v "Environnement inscrit dans les logs (production, staging, development…)" "$envn" ok_envname "nom simple en minuscules"
      [ "$v" = "$envn" ] || MAM_ENV_OPT=$v
    fi
    if [ -z "$STORAGE_ROOT" ]; then
      ask_val v "Dossier de l'hôte où les stockages SMB/NFS sont montés" "$sroot" ok_dir "chemin absolu sans espace"
      [ "$v" = "$sroot" ] || STORAGE_ROOT=$v
    fi
  fi

  # 3. Production (HTTPS par Traefik) : nom de Grafana, certificat
  if [ "$prod" = 1 ]; then
    gh=$GRAFANA_HOST_OPT
    if [ -z "$gh" ]; then
      gh=$(grep -m1 '^GRAFANA_HOST=' "$pe" 2>/dev/null | cut -d= -f2- || true)
      { is_host "$gh" && [[ "$gh" != *example.org ]]; } || gh=grafana.$HTTPS_OPT
    fi
    printf '\n\033[1mProduction (HTTPS)\033[0m\n'
    printf '  ..      Grafana : https://%s ; certificat : %s\n' "$gh" "$([ -n "$TLS_CERT_OPT" ] && echo "$TLS_CERT_OPT" || echo "actuel (autorité locale par défaut)")"
    if confirm_soft "Modifier le nom de Grafana ou le certificat ?"; then
      if [ -z "$GRAFANA_HOST_OPT" ]; then
        ask_val v "Nom HTTPS de Grafana (doit pointer vers ce serveur)" "$gh" ok_host "nom DNS, ex. grafana.mam.lan"
        [ "$v" = "$gh" ] || GRAFANA_HOST_OPT=$v
      fi
      if [ -z "$TLS_CERT_OPT" ] && ask_yn "Installer un certificat réel (fichiers PEM) au lieu de l'autorité locale ?" n; then
        ask_val TLS_CERT_OPT "Certificat (chaîne complète, PEM)" "" ok_file "fichier lisible"
        ask_val TLS_KEY_OPT "Clé privée du certificat (PEM)" "" ok_file "fichier lisible"
      fi
    fi
  fi
}

# --- Capacité, GPU, base de données, durées de conservation, ressources par service ---------------------------
# Trois groupes : valeurs en place affichées, puis « Modifier … ? ». Entrée : valeur inchangée.
show_value() { printf '  ..      %-28s %-12s %s\n' "$1" "$2" "$3"; }   # show_value CLÉ VALEUR DESCRIPTION
ask_key() {   # ask_key CLÉ "description" VALEUR_ACTUELLE CONTRÔLE "valeur attendue" → ANSWER (vide : inchangé)
  while :; do
    ANSWER=""; read -r -p "  ?     ${2^} ($1) [$3] : " ANSWER || die "saisie interrompue : rien n'a été modifié."
    ANSWER=${ANSWER,,}
    if [ -z "$ANSWER" ] || [ "$ANSWER" = "$3" ]; then ANSWER=""; return; fi
    "$4" "$1" "$ANSWER" && return
    printf '  ..    valeur invalide (%s), recommencer (Entrée : %s)\n' "$5" "$3"
  done
}

ask_capacity() {
  local line key var desc def cur
  printf '\n\033[1mCapacité\033[0m\n'
  for line in "${CAPACITY[@]}"; do
    IFS='|' read -r key var desc def <<< "$line"
    [ "$key" != FFMPEG_MAX_GPU_CONTAINERS ] || continue        # demandé à part (ask_gpu)
    if [ -n "${!var}" ]; then cur="${!var} (option)"; else cur=$(capacity_current "$key" "$def"); fi
    show_value "$key" "$cur" "$desc"
  done
  confirm_soft "Modifier la capacité ?" || return 0
  for line in "${CAPACITY[@]}"; do
    IFS='|' read -r key var desc def <<< "$line"
    [ "$key" != FFMPEG_MAX_GPU_CONTAINERS ] || continue        # demandé à part (ask_gpu)
    [ -z "${!var}" ] || continue                              # option déjà donnée : pas redemandée
    ask_key "$key" "$desc" "$(capacity_current "$key" "$def")" capacity_ok "voir les valeurs indiquées"
    [ -z "$ANSWER" ] || { [ "$key" = API_MEMORY ] && [ "$ANSWER" = auto ]; } || printf -v "$var" '%s' "$ANSWER"
  done
}

# Toujours posées avec un GPU : nombre de conteneurs (sauf --ffmpeg-gpu-max), à augmenter sur une grosse carte, et mémoire
# de Whisper (pas d'option), à augmenter quand une transcription échoue avec le code 137.
ask_gpu() {
  local key=FFMPEG_MAX_GPU_CONTAINERS gpu cur
  gpu=${OPT_GPU:-$(inst_get MAM_INSTALL_GPU)}
  [ "$gpu" != off ] || return 0
  printf '\n\033[1mTraitements sur GPU\033[0m\n'
  if [ -z "$FFMPEG_GPU_MAX" ]; then
    ask_key "$key" "conteneurs FFmpeg sur GPU par serveur de traitement, en plus de ceux du processeur (auto : 6)" "$(capacity_current "$key" auto)" capacity_ok "auto ou 0 à 10"
    FFMPEG_GPU_MAX=$ANSWER
  fi
  key=FFMPEG_CONTAINER_MEMORY_GPU
  cur=$(res_current "$key"); [ "$cur" != défaut ] || cur=1536m
  ask_key "$key" "mémoire d'une transcription, à augmenter si elle échoue avec le code 137" "$cur" res_ok "128m à 64g, ex. 2g"
  [ -z "$ANSWER" ] || RES_OPT[$key]=$ANSWER
}

# Toujours posées (pas d'option) : dossier des copies locales ; avec un worker, seconde base prête à prendre le relais.
ask_database() {
  local key=DB_BACKUP_HOST_ROOT file=$ENV_FILE cur dir
  [ "$MODE_OPT" = swarm ] && file=deploy/swarm/mam.env
  printf '\n\033[1mBase de données\033[0m\n'
  if [ -z "${SET_VALUES[$key]+x}" ]; then
    cur=$(setting_value "$file" "$key")
    ask_val dir "Dossier des sauvegardes locales de la base (sous-dossier BACKUP ; activées dans Paramètres)" "$cur" ok_dir "chemin absolu sans espace"
    [ "$dir" = "$cur" ] || { SET_KEYS+=("$key"); SET_VALUES[$key]=$dir; }
  fi
  [ "$MODE_OPT" = swarm ] && { [ ${#WORKERS[@]} -gt 0 ] || [ -n "$(inst_get MAM_WORKERS)" ]; } || return 0
  if ask_yn "Réplique de PostgreSQL sur le worker, qui prend le relais si la base tombe en panne ?" \
    "$([ "$(inst_get POSTGRES_REPLICA)" = off ] && echo n || echo o)"; then PG_REPLICA_ANSWER=auto; else PG_REPLICA_ANSWER=off; fi
}

ask_retention() {
  local file=$ENV_FILE line key
  [ -f "$file" ] || [ ! -f deploy/swarm/mam.env ] || file=deploy/swarm/mam.env
  printf '\n\033[1mDurées de conservation et proxys\033[0m\n'
  for line in "${SETTINGS[@]}"; do
    key=${line%%|*}; show_value "$key" "$(setting_value "$file" "$key")" "$(setting_field "$key" 3)"
  done
  confirm_soft "Modifier les durées de conservation et les proxys ?" || return 0
  for line in "${SETTINGS[@]}"; do
    key=${line%%|*}
    ask_key "$key" "$(setting_field "$key" 3)" "$(setting_value "$file" "$key")" setting_ok "voir l'unité indiquée"
    [ -n "$ANSWER" ] || continue
    [ -n "${SET_VALUES[$key]+x}" ] || SET_KEYS+=("$key")
    SET_VALUES[$key]=$ANSWER
  done
}

ask_resources() {
  local line key opt kind desc expected
  printf '\n\033[1mRessources par service\033[0m\n'
  for line in "${RESOURCES[@]}"; do
    IFS='|' read -r key opt kind desc <<< "$line"
    [ "$opt" = "(question)" ] || show_value "$key" "$(res_current "$key")" "$desc"
  done
  confirm_soft "Modifier les ressources par service (CPU, mémoire) ?" || return 0
  for line in "${RESOURCES[@]}"; do
    IFS='|' read -r key opt kind desc <<< "$line"
    [ "$opt" != "(question)" ] && [ -z "${RES_OPT[$key]+x}" ] || continue   # déjà demandée, ou option donnée
    expected="128m à 64g, ex. 2g"; [ "$kind" != cpu ] || expected="0.5 à 16, ex. 1.5"
    ask_key "$key" "$desc" "$(res_current "$key")" res_ok "$expected"
    [ -z "$ANSWER" ] || RES_OPT[$key]=$ANSWER
  done
}

ask_settings() {
  asking || return 0
  [ "$HW_DONE" = 1 ] || ask_capacity
  ask_gpu
  ask_database
  ask_retention
  [ "$HW_DONE" = 1 ] || ask_resources
}
