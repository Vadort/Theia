# shellcheck shell=bash
# scripts/install.sh — matériel des serveurs et configuration conseillée (processeur, mémoire, carte NVIDIA).
# Chargé par scripts/install.sh, jamais lancé seul.
#
# Rien n'est appliqué sans accord : tableau « en place / conseillé », puis Appliquer, Modifier ou Garder. Les valeurs
# retenues passent par les mêmes variables que les options (--api-workers, --ffmpeg-max…) ; une option donnée l'emporte.
#   --hardware        affiche le tableau et s'arrête (aucune modification)
#   --profile auto    applique la configuration conseillée sans question

HW_ROWS=()   # « CLÉ|service » dans l'ordre d'affichage
declare -A ADVICE=() HW_NOTE=()
HW_WARN=()

# --- Lecture du matériel ---------------------------------------------------------------------------------------------
# Une ligne « CPU MÉMOIRE_MO VRAM_MO NOM_DU_GPU » (VRAM 0 : pas de carte utilisable).
HW_PROBE='n=$(nproc 2>/dev/null || echo 0); m=$(awk "/MemTotal/ {print int(\$2/1024)}" /proc/meminfo)
g=$(command -v nvidia-smi >/dev/null && timeout 20 nvidia-smi --query-gpu=memory.total,name --format=csv,noheader,nounits 2>/dev/null | head -n1)
case "$g" in [0-9]*,*) ;; *) g="0, " ;; esac
echo "$n $m ${g%%,*} ${g#*, }"'
hw_valid() { [[ "$1" =~ ^[1-9][0-9]*\ [1-9][0-9]*\ [0-9]+(\ .*)?$ ]]; }
hw_local() {
  local g
  g=$(command -v "${MAM_INSTALL_NVIDIA_SMI:-nvidia-smi}" >/dev/null \
    && timeout 20 "${MAM_INSTALL_NVIDIA_SMI:-nvidia-smi}" --query-gpu=memory.total,name --format=csv,noheader,nounits 2>/dev/null | head -n1) || true
  [[ "$g" =~ ^[0-9]+,\  ]] || g="0, "
  printf '%s %s %s %s' "${MAM_INSTALL_NPROC:-$(nproc)}" "${MAM_INSTALL_MEM_MB:-$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)}" "${g%%,*}" "${g#*, }"
}
# HW_M_* : ce serveur ; HW_W_* : le plus petit worker (un seul réglage pour tous) ; HW_WN : nombre de workers.
hw_detect() {
  local line w list name c m v
  HW_LINES=() HW_WN=0 HW_UNREAD=""
  read -r HW_M_CPU HW_M_MEM HW_M_VRAM name <<< "$(hw_local)"
  HW_LINES+=("ce serveur|$HW_M_CPU|$HW_M_MEM|$HW_M_VRAM|$name")
  list="${WORKERS[*]}"
  if [ -z "$list" ] && [ "$MODE_OPT" != compose ]; then
    list=$(grep -h '^MAM_WORKERS=' deploy/swarm/local.override.env 2>/dev/null | tail -n1 | cut -d= -f2- | tr -d '"' || true)
  fi
  for w in $list; do
    line=$(wsh_to "$w" "$HW_PROBE" 2>/dev/null | tail -n1) || line=""
    hw_valid "$line" || { HW_UNREAD+="${HW_UNREAD:+, }$w"; continue; }
    read -r c m v name <<< "$line"
    HW_LINES+=("worker $w|$c|$m|$v|$name")
    if [ "$HW_WN" = 0 ]; then HW_W_CPU=$c HW_W_MEM=$m HW_W_VRAM=$v
    else
      [ "$c" -ge "$HW_W_CPU" ] || HW_W_CPU=$c
      [ "$m" -ge "$HW_W_MEM" ] || HW_W_MEM=$m
      [ "$v" -ge "$HW_W_VRAM" ] || HW_W_VRAM=$v
    fi
    HW_WN=$((HW_WN + 1))
  done
}

# --- Configuration conseillée ----------------------------------------------------------------------------------------
hw_put() { ADVICE[$1]=$2; HW_NOTE[$1]=$4; HW_ROWS+=("$1|$3"); }   # hw_put CLÉ VALEUR SERVICE RAISON
hw_min() { [ "$1" -le "$2" ] && echo "$1" || echo "$2"; }

# hw_advise WORKERS CPU MÉMOIRE [CPU_WORKER MÉMOIRE_WORKER] VRAM : calcul seul, sans lire la machine (testé tel quel).
# WORKERS = 0 : tous les services partagent un serveur ; sinon données, API et supervision ici, FFmpeg sur les workers.
hw_advise() {
  local nw=$1 mc=$2 mm=$3 fc=$4 fm=$5 vram=$6
  local api api_mb es pg minio prom loki base svc total cpu gpu budget per large secondary=1500
  local copies=1; { [ "$nw" = 0 ] && [ "$MODE_OPT" != swarm ]; } || copies=2      # réplicas de l'API en Swarm
  ADVICE=() HW_NOTE=() HW_ROWS=() HW_WARN=()

  # 1. Données et API. Serveur partagé avec FFmpeg : ces services comptent sur la moitié de la mémoire.
  base=$mm; [ "$nw" -gt 0 ] || base=$((mm / 2))
  if   [ "$base" -ge 47000 ]; then es=4096 pg=8192 minio=4096 prom=2048 loki=1024
  elif [ "$base" -ge 23000 ]; then es=2048 pg=4096 minio=3072 prom=2048 loki=1024
  elif [ "$base" -ge 11000 ]; then es=1024 pg=2048 minio=1638 prom=1024 loki=512
  elif [ "$base" -ge 5500 ];  then es=512  pg=1024 minio=1638 prom=768  loki=512
  else                             es=512  pg=512  minio=1024 prom=512  loki=512; fi
  # Au-delà de 4 processus par copie, l'API n'a jamais été le point lent, et les connexions PostgreSQL manqueraient.
  if [ "$mc" -ge 8 ] && [ "$base" -ge 11000 ]; then api=4
  elif [ "$mc" -ge 4 ] && [ "$base" -ge 3500 ]; then api=2
  else api=1; fi
  api_mb=$((api * 512 > 1024 ? api * 512 : 1024))
  # Copie de PostgreSQL sur le premier worker, avec la même limite de mémoire : un quart de ce worker au plus.
  if [ "$nw" -gt 0 ]; then while [ "$pg" -gt $((fm / 4)) ] && [ "$pg" -gt 512 ]; do pg=$((pg / 2)); done; fi
  if [ "${HW_MON:-1}" = 0 ]; then prom=0 secondary=700; fi
  [ "${HW_LOGS:-1}" = 1 ] || loki=0
  svc=$((api_mb * copies + pg + minio + 384 + (es * 2 > es + 1536 ? es * 2 : es + 1536) + prom + loki + secondary))

  # 2. Mémoire de FFmpeg : 80 % d'un worker (règle du lanceur), ou ce que les autres services laissent sur un serveur.
  budget=$((fm * 8 / 10))
  if [ "$nw" = 0 ]; then total=$((mm * 95 / 100 - svc - 1536)); [ "$budget" -le "$total" ] || budget=$total; fi

  # 3. Conteneurs FFmpeg : 24 par serveur, GPU compris. Beaucoup de places à 2 processeurs plutôt que peu de grandes :
  # FFmpeg exploite mal beaucoup de cœurs sur un seul fichier, et la file se vide mieux.
  gpu=0
  # 8 places : carte de 8 Go, 12 processeurs, et 950 Mo par conteneur (valeur mesurée) une fois les places CPU servies.
  if   [ "$vram" -ge 7500 ] && [ "$fc" -ge 12 ] && [ $((budget / ($(hw_min $((fc / 2)) $((FFMPEG_NODE_MAX - 8))) + 8))) -ge 950 ]; then gpu=8
  elif [ "$vram" -ge 3500 ]; then gpu=6
  elif [ "$vram" -ge 1900 ]; then gpu=3
  elif [ "$vram" -gt 0 ];    then gpu=1; fi
  [ "$fc" -ge 4 ] || gpu=$(hw_min "$gpu" 3)
  if [ "$fc" -lt 4 ]; then cpu=$fc
  else cpu=$((fc / 2)); [ "$cpu" -ge 4 ] || cpu=4; fi
  cpu=$(hw_min "$cpu" $((FFMPEG_NODE_MAX - gpu)))
  # 768 Mo au moins par conteneur : la mémoire manquante retire des places, d'un côté puis de l'autre.
  while [ $((budget / (cpu + gpu))) -lt 768 ] && [ $((cpu + gpu)) -gt 1 ]; do
    if [ "$gpu" -gt "$cpu" ] || [ "$cpu" = 1 ]; then gpu=$((gpu - 1)); else cpu=$((cpu - 1)); fi
  done
  if [ "$budget" -lt 768 ]; then
    HW_WARN+=("mémoire insuffisante pour tous les services et FFmpeg : un seul traitement à la fois, arrêts possibles faute de mémoire. 16 Go conseillés, ou --no-monitoring.")
    budget=768
  fi
  per=$((budget / (cpu + gpu) / 50 * 50)); [ "$per" -ge 768 ] || per=768
  per=$(hw_min "$per" 2048)
  # Grand conteneur (4K, transcription sur processeur) : 2,8 Go au moins, en nombre entier de places.
  large=$((per * ((2800 + per - 1) / per)))
  if [ "$fc" -lt 4 ]; then HW_WARN+=("$fc processeur(s) pour FFmpeg : 4 au minimum conseillés, les traitements seront lents."); fi

  # 4. Tableau : CLÉ, valeur, service, raison.
  hw_put API_WORKERS "$api" "API" "processus par copie"
  hw_put API_MEMORY "${api_mb}m" "API" "512 Mo par processus"
  hw_put POSTGRES_MEMORY "${pg}m" "PostgreSQL" "cache réglé en conséquence$([ "$nw" = 0 ] || echo " ; vaut aussi pour sa copie du worker")"
  hw_put ES_HEAP "${es}m" "Elasticsearch" "limite du conteneur : $((es * 2 > es + 1536 ? es * 2 : es + 1536)) Mo"
  hw_put MINIO_MEMORY "${minio}m" "MinIO" "médias"
  if [ "$mc" -ge 8 ]; then hw_put INDEXER_CPUS 1 "Indexation" "scans de stockages"; hw_put INDEXER_MEMORY 512m "Indexation" "scans de stockages"; fi
  if [ "$fc" -ge 8 ]; then
    hw_put WORKFLOW_CPUS 1 "Workflows" "moteur seul : les traitements sont dans FFmpeg"
    hw_put WORKFLOW_MEMORY 512m "Workflows" "moteur seul"
    hw_put GUARDIAN_CPUS 1 "Intégrité" "empreintes des médias"
    hw_put TRANSCODER_CPUS 2 "Pilotage FFmpeg" "proxys en direct"
    hw_put INGEST_CPUS 4 "Ingest" "enregistrement encodé (MXL en Full HD)"
  fi
  if [ "$fm" -ge 23000 ]; then hw_put TRANSCODER_MEMORY 2g "Pilotage FFmpeg" "proxys en direct"; hw_put INGEST_MEMORY 2g "Ingest" "enregistrement encodé"; fi
  hw_put FFMPEG_MAX_CONTAINERS "$((nw > 1 ? cpu * nw : cpu))" "Traitements" "conteneurs sur processeur$([ "$nw" -le 1 ] || echo ", pour les $nw workers")"
  hw_put FFMPEG_MAX_GPU_CONTAINERS "$gpu" "Traitements" "$([ "$gpu" -gt 0 ] && echo "conteneurs sur la carte NVIDIA, en plus" || echo "aucune carte NVIDIA utilisable")"
  hw_put FFMPEG_CPUS auto "Traitements" "$(CPUS=$fc ffmpeg_cpus_auto "$cpu") processeur(s) par conteneur"
  hw_put FFMPEG_CONTAINER_MEMORY "${per}m" "Traitements" "par conteneur"
  hw_put FFMPEG_CONTAINER_MEMORY_LARGE "${large}m" "Traitements" "4K et transcription sur processeur"
  [ "$prom" = 0 ] || hw_put PROMETHEUS_MEMORY "${prom}m" "Supervision" "métriques"
  [ "$loki" = 0 ] || hw_put LOKI_MEMORY "${loki}m" "Supervision" "logs"
}

# --- Affichage et choix ----------------------------------------------------------------------------------------------
hw_option() {   # variable de l'option d'une clé de capacité (vide : ressource par service, RES_OPT)
  local s; for s in "${CAPACITY[@]}"; do [ "${s%%|*}" != "$1" ] || { cut -d'|' -f2 <<< "$s"; return; }; done; }
hw_default() { local s; for s in "${CAPACITY[@]}"; do [ "${s%%|*}" != "$1" ] || { printf '%s' "${s##*|}"; return; }; done; printf 'défaut'; }
hw_given() { local o; o=$(hw_option "$1"); [ "$1$FFMPEG_MAX_DEFAULTED" != FFMPEG_MAX_CONTAINERS1 ] || return 1; if [ -n "$o" ]; then [ -n "${!o}" ]; else [ -n "${RES_OPT[$1]+x}" ]; fi; }
hw_current() {   # valeur en place ; places GPU « auto » : le nombre que le script écrirait
  if [ "$1" = FFMPEG_MAX_GPU_CONTAINERS ]; then local GPU_MODE; GPU_MODE=${OPT_GPU:-$(inst_get MAM_INSTALL_GPU)}; gpu_places "$(hw_value "$1")"
  else hw_value "$1"; fi
}
hw_value() {
  local o; o=$(hw_option "$1")
  if [ -z "$o" ]; then hw_running "$1" "$(res_current "$1")"
  elif [ -n "${!o}" ]; then printf '%s' "${!o}"
  else hw_running "$1" "$(capacity_current "$1" "$(hw_default "$1")")"; fi
}
hw_running() {   # hw_running CLÉ VALEUR : en production, production.env complète les réglages du cluster (scripts/swarm.sh)
  local k=$1 v f=deploy/swarm/production.env
  [ "$k" != ES_HEAP ] || k=ES_JAVA_OPTS
  if [ ! -f "$ENV_FILE" ] && [ -f "$f" ] && grep -qs '^MAM_INSTALL_DEPLOY=prod' deploy/swarm/local.override.env \
     && ! grep -qs "^$k=" deploy/swarm/local.override.env; then
    v=$(grep -m1 "^$k=" "$f" | cut -d= -f2- | tr -d '"' || true)
    if [ "$1" = ES_HEAP ]; then [[ "$v" =~ -Xmx([0-9]+[mMgG]) ]] && v=${BASH_REMATCH[1]} || v=""; fi
    [ -z "$v" ] || { printf '%s' "${v,,}"; return; }
  fi
  printf '%s' "$2"
}
hw_same() {   # 1g et 1024m : même valeur
  local a b; [ "$1" != "$2" ] || return 0
  a=$(size_mb "$1") && b=$(size_mb "$2") && [ "$a" = "$b" ]
}
hw_use() { local o; o=$(hw_option "$1"); if [ -n "$o" ]; then printf -v "$o" '%s' "$2"; else RES_OPT[$1]=$2; fi; }   # hw_use CLÉ VALEUR
hw_pad() { local n=$((${2} - ${#1})); [ "$n" -gt 0 ] || n=1; printf '%s%*s' "$1" "$n" ''; }   # largeur en caractères, pas en octets

hw_show() {
  local l n c m v g key svc cur last="" mark
  printf '\n\033[1mMatériel détecté\033[0m\n'
  for l in "${HW_LINES[@]}"; do
    IFS='|' read -r n c m v g <<< "$l"
    printf '  ..      %s : %s CPU, %s Go de mémoire, %s\n' "$n" "$c" "$(((m + 512) / 1024))" \
      "$([ "$v" -gt 0 ] && echo "$g ($(((v + 512) / 1024)) Go)" || echo "pas de carte NVIDIA utilisable")"
  done
  [ -z "$HW_UNREAD" ] || warn "matériel illisible par SSH : $HW_UNREAD (non compté dans le conseil)."
  [ "$HW_WN" -le 1 ] || info "réglages calculés sur le plus petit worker : ils valent pour tous."
  printf '\n\033[1mConfiguration conseillée\033[0m\n'
  printf '          %s%s%s%s\n' "$(hw_pad Service 17)" "$(hw_pad Réglage 31)" "$(hw_pad 'En place' 11)" "Conseillé"
  for l in "${HW_ROWS[@]}"; do
    IFS='|' read -r key svc <<< "$l"; cur=$(hw_current "$key")
    mark=" "; hw_same "$cur" "${ADVICE[$key]}" || mark="→"
    printf '        %s %s%s%s%s%s\n' "$mark" "$(hw_pad "$([ "$svc" = "$last" ] || echo "$svc")" 17)" "$(hw_pad "$key" 31)" "$(hw_pad "$cur" 11)" \
      "$(hw_pad "${ADVICE[$key]}" 9)" "${HW_NOTE[$key]}"
    last=$svc
  done
  for l in "${HW_WARN[@]}"; do warn "$l"; done
}

hw_apply() {   # options déjà données : jamais remplacées
  local l key
  for l in "${HW_ROWS[@]}"; do key=${l%%|*}; hw_given "$key" || hw_use "$key" "${ADVICE[$key]}"; done
}

hw_edit() {   # ligne par ligne, valeur conseillée proposée
  local l key svc
  for l in "${HW_ROWS[@]}"; do
    IFS='|' read -r key svc <<< "$l"
    hw_given "$key" && continue
    if [ -n "$(hw_option "$key")" ]; then ask_key "$key" "$svc : ${HW_NOTE[$key]}" "${ADVICE[$key]}" capacity_ok "voir --settings"
    else ask_key "$key" "$svc : ${HW_NOTE[$key]}" "${ADVICE[$key]}" res_ok "voir --settings"; fi
    hw_use "$key" "${ANSWER:-${ADVICE[$key]}}"
  done
}

HW_DONE=0   # 1 : capacité et ressources déjà choisies ici, pas redemandées ensuite
advise_hardware() {
  asking || [ "$SHOW_HARDWARE" = 1 ] || [ "$PROFILE" = auto ] || return 0
  local vram l r differs=0 logs mon gpu
  gpu=${OPT_GPU:-$(inst_get MAM_INSTALL_GPU)}; mon=${OPT_MON:-$(inst_get MAM_INSTALL_MONITORING)}; logs=${OPT_LOGS:-$(inst_get MAM_INSTALL_LOGS)}
  hw_detect
  HW_LOGS=${logs:-1} HW_MON=${mon:-1}; [ "$HW_LOGS" = 1 ] || HW_MON=0
  if [ "$HW_WN" -gt 0 ]; then vram=$HW_W_VRAM; [ "$gpu" != off ] || vram=0; hw_advise "$HW_WN" "$HW_M_CPU" "$HW_M_MEM" "$HW_W_CPU" "$HW_W_MEM" "$vram"
  else vram=$HW_M_VRAM; [ "$gpu" != off ] || vram=0; hw_advise 0 "$HW_M_CPU" "$HW_M_MEM" "$HW_M_CPU" "$HW_M_MEM" "$vram"; fi
  hw_show
  if [ "$SHOW_HARDWARE" = 1 ]; then
    printf '\nAucune modification faite. Pour appliquer ces valeurs : --profile auto, ou répondre aux questions du script.\n'; exit 0
  fi
  if [ -n "$HW_UNREAD" ] && [ "$HW_WN" = 0 ]; then
    [ "$PROFILE" != auto ] || die "--profile auto : aucun worker lisible par SSH ($HW_UNREAD). Installer une clé (ssh-copy-id), puis relancer."
    info "configuration conseillée non proposée sans le matériel des workers."; return 0
  fi
  if [ "$PROFILE" = auto ]; then hw_apply; ok "configuration conseillée retenue (--profile auto)"; HW_DONE=1; return 0; fi
  for l in "${HW_ROWS[@]}"; do hw_same "$(hw_current "${l%%|*}")" "${ADVICE[${l%%|*}]}" || differs=1; done
  [ "$differs" = 1 ] || { ok "déjà conforme à la configuration conseillée"; return 0; }
  printf '  1) appliquer la configuration conseillée\n  2) la modifier ligne par ligne\n  3) garder les valeurs en place\n'
  while :; do
    r=""; read -r -p "  ?     Configuration [1/2/3] (Entrée : $1) " r || r=""
    case "${r:-$1}" in
      1) hw_apply; HW_DONE=1; return 0 ;;
      2) hw_edit; HW_DONE=1; return 0 ;;
      3) return 0 ;;
    esac
    printf '  Réponse attendue : 1, 2 ou 3.\n'
  done
}
# Première installation : conseil proposé par défaut ; relance : les valeurs en place restent par défaut.
ask_hardware() { if [ -f "$ENV_FILE" ] || [ -f deploy/swarm/local.override.env ]; then advise_hardware 3; else advise_hardware 1; fi; }
