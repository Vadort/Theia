# shellcheck shell=bash
# scripts/install.sh — emplacement et espace maximal des médias (MinIO).
# Chargé par scripts/install.sh, jamais lancé seul.

# =========================================================================================================
step "Stockage des médias (MinIO)"
# Les médias (originaux, proxys, pivots) sont le plus gros volume de Theia. Par défaut dans le volume Docker, donc sur le
# disque de Docker et du système : un disque séparé est détecté et proposé, puis l'espace maximal demandé (proposition :
# 90 % de l'espace libre). Swarm : MinIO tourne sur le nœud « data », celui où le script est lancé.
disk_of() {   # disque physique d'un périphérique (partition → disque ; LVM/LUKS → disque sous-jacent)
  local dev=${1%%\[*}
  lsblk -nrso NAME,TYPE "$dev" 2>/dev/null | awk '$2 == "disk" {print $1; exit}'
}
minio_disks() {   # disques séparés de celui de Docker : POINT_DE_MONTAGE|OCTETS_LIBRES|DISQUE|TYPE (un par ligne)
  if [ -n "${MAM_INSTALL_DISKS+x}" ]; then printf '%s' "$MAM_INSTALL_DISKS" | tr ';' '\n'; return 0; fi  # tests
  local droot target src fs avail d seen=" "
  droot=$(disk_of "$(findmnt -no SOURCE -T "$DOCKER_ROOT" 2>/dev/null)")
  while read -r target src fs avail; do
    case "$target" in /boot*|/efi*|/snap/*|/var/lib/docker*|/run/*|/tmp*) continue ;; esac
    src=${src%%\[*}; d=$(disk_of "$src")
    [ -n "$d" ] && [ "$d" != "$droot" ] || continue
    [ "$(lsblk -dno RM "/dev/$d" 2>/dev/null | tr -d ' ')" != 1 ] || continue          # clé USB, disque amovible
    [[ "$seen" != *" $src "* ]] || continue; seen+="$src "
    [ "${avail:-0}" -ge $((50 * 1024 ** 3)) ] || continue                                # 50 Go libres au moins
    printf '%s|%s|%s|%s\n' "$target" "$avail" "$d" "$fs"
  done < <(findmnt -rn -b -o TARGET,SOURCE,FSTYPE,AVAIL -t ext4,xfs,btrfs,f2fs 2>/dev/null)
  return 0
}
avail_bytes() { local p=$1; while [ ! -d "$p" ]; do p=$(dirname "$p"); done; df -B1 --output=avail "$p" | tail -n1 | tr -d ' '; }
gib() { echo $(( $1 / 1024 ** 3 )); }
root_do() {   # mkdir, chown, cp, find, du : sans sudo si les droits suffisent, sinon par sudo (dossiers de root)
  "$@" 2>/dev/null && return 0
  [ "$(id -u)" != 0 ] && command -v sudo >/dev/null || return 1
  sudo "$@"
}
if [ "$MODE" = swarm ]; then MINIO_ENV_FILE=deploy/swarm/local.override.env; MINIO_SET_FILE=deploy/swarm/mam.env
else MINIO_ENV_FILE=$ENV_FILE; MINIO_SET_FILE=$ENV_FILE; fi
MINIO_CUR_DIR=$(grep -m1 '^MINIO_DATA_DIR=' "$MINIO_ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)
MINIO_DIR=$MINIO_CUR_DIR
INTERACTIVE=0; [ "$YES" = 0 ] && [ -t 0 ] && INTERACTIVE=1
if [ -n "$MINIO_DIR_OPT" ]; then
  [ "$MINIO_DIR_OPT" = docker ] && MINIO_DIR= || MINIO_DIR=$MINIO_DIR_OPT
elif [ -z "$MINIO_CUR_DIR" ]; then
  mapfile -t DISKS < <(minio_disks)
  if [ ${#DISKS[@]} -eq 0 ]; then
    info "aucun disque séparé de celui de Docker ($DOCKER_ROOT) : médias dans le volume Docker"
  elif [ "$INTERACTIVE" = 1 ]; then
    printf '\n  Disque(s) séparé(s) de celui de Docker et du système, pour les médias (originaux, proxys, pivots) :\n'
    for i in "${!DISKS[@]}"; do
      IFS='|' read -r t a d f <<< "${DISKS[$i]}"
      printf '    %d) %-32s %6s Go libres  (disque %s, %s)\n' $((i + 1)) "$t" "$(gib "$a")" "$d" "$f"
    done
    while :; do
      r=""; read -r -p "  ?     Mettre les médias MinIO sur l'un d'eux ? numéro, ou Entrée pour le volume Docker : " r
      [ -z "$r" ] && break
      if [[ "$r" =~ ^[0-9]+$ ]] && [ "$r" -ge 1 ] && [ "$r" -le ${#DISKS[@]} ]; then
        t=${DISKS[$((r - 1))]%%|*}; MINIO_DIR="${t%/}/theia-minio"; break
      fi
      printf '  ..    choix invalide (1 à %d, ou Entrée)\n' ${#DISKS[@]}
    done
  else
    for x in "${DISKS[@]}"; do IFS='|' read -r t a d f <<< "$x"
      info "disque séparé détecté : $t ($(gib "$a") Go libres, disque $d) ; --minio-dir ${t%/}/theia-minio pour y placer les médias"
    done
  fi
fi
[ -z "$MINIO_DIR" ] || minio_dir_ok "$MINIO_DIR" || die "MINIO_DATA_DIR invalide ($MINIO_DIR) : chemin absolu attendu."
case "$MINIO_DIR/" in "${DOCKER_ROOT%/}"/*) die "--minio-dir : choisir un dossier hors de $DOCKER_ROOT" ;; esac

# Changement de dossier : médias existants copiés (MinIO arrêté), ancien emplacement conservé.
if [ "$MINIO_DIR" != "$MINIO_CUR_DIR" ]; then
  if [ -n "$MINIO_CUR_DIR" ]; then OLD_SRC=$MINIO_CUR_DIR
  else OLD_SRC=$(docker volume inspect mam_miniodata --format '{{.Mountpoint}}' 2>/dev/null || true); fi
  if [ -n "$MINIO_DIR" ]; then
    root_do mkdir -p "$MINIO_DIR" || die "impossible de créer $MINIO_DIR"
    [ -z "$(root_do find "$MINIO_DIR" -mindepth 1 -maxdepth 1 2>/dev/null | head -n1)" ] \
      || [ -z "$OLD_SRC" ] || [ -z "$(root_do find "$OLD_SRC" -mindepth 1 -maxdepth 1 2>/dev/null | head -n1)" ] \
      || die "$MINIO_DIR n'est pas vide et des médias existent déjà ($OLD_SRC) : choisir un dossier vide."
  fi
  if [ -n "$OLD_SRC" ] && [ -n "$(root_do find "$OLD_SRC" -mindepth 1 -maxdepth 1 2>/dev/null | head -n1)" ]; then
    DST=${MINIO_DIR:-$(docker volume inspect mam_miniodata --format '{{.Mountpoint}}' 2>/dev/null)}
    [ -n "$DST" ] || die "volume mam_miniodata introuvable : retour au volume Docker impossible sans lui."
    USED=$(root_do du -sb "$OLD_SRC" | cut -f1)
    [ "$(avail_bytes "$DST")" -gt $((USED + 1024 ** 3)) ] || die "pas assez de place dans $DST pour $(gib "$USED") Go de médias."
    confirm "Copier les médias ($(( USED / 1024 ** 2 )) Mo) de $OLD_SRC vers $DST ? MinIO est arrêté pendant la copie ; l'ancien emplacement est conservé."
    if [ "$MODE" = swarm ]; then
      docker service scale -d mam_minio=0 >/dev/null 2>&1 || true
      for _ in $(seq 60); do docker ps -q -f name='^mam_minio\.' | grep -q . || break; sleep 1; done
    else docker compose stop minio >/dev/null 2>&1 || true; fi
    root_do cp -a "$OLD_SRC/." "$DST/" || die "copie des médias échouée : rien n'est changé (MinIO repart sur $OLD_SRC au démarrage)."
    [ "$(root_do find "$OLD_SRC" | wc -l)" = "$(root_do find "$DST" | wc -l)" ] || die "copie incomplète vers $DST : vérifier puis relancer."
    ok "médias copiés vers $DST ($(( USED / 1024 ** 2 )) Mo) ; ancien emplacement conservé : $OLD_SRC"
    [ -n "$MINIO_CUR_DIR" ] || MANUAL+=("Médias MinIO déplacés vers $MINIO_DIR : après vérification, l'ancien volume peut être supprimé (docker volume rm mam_miniodata).")
  fi
fi
if [ -n "$MINIO_DIR" ]; then
  root_do mkdir -p "$MINIO_DIR" && root_do chown -R "$MINIO_UID:$MINIO_UID" "$MINIO_DIR" \
    || die "impossible de préparer $MINIO_DIR (propriétaire $MINIO_UID, utilisateur de MinIO)"
  ok "médias MinIO : $MINIO_DIR ($(gib "$(avail_bytes "$MINIO_DIR")") Go libres)"
else ok "médias MinIO : volume Docker (sous $DOCKER_ROOT, $(gib "$(avail_bytes "$DOCKER_ROOT")") Go libres)"; fi

# Espace maximal : option > réponse > valeur en place (proposition au premier passage : 90 % de l'espace libre).
MINIO_FREE=$(avail_bytes "${MINIO_DIR:-$DOCKER_ROOT}")
MINIO_CUR_MAX=$(grep -m1 '^MINIO_MAX_SIZE=' "$MINIO_SET_FILE" 2>/dev/null | cut -d= -f2- || true)
MINIO_MAX=${MINIO_MAX_OPT:-$MINIO_CUR_MAX}
if [ -z "$MINIO_MAX_OPT" ] && [ "$INTERACTIVE" = 1 ]; then
  sugg=${MINIO_CUR_MAX:-$(( MINIO_FREE * 9 / 10 / 1024 ** 3 ))g}; [ "$sugg" != 0g ] || sugg=0
  while :; do
    r=""; read -r -p "  ?     Espace maximal des médias, ex. 500g ou 2t ; 0 = sans limite ($(gib "$MINIO_FREE") Go libres) [$sugg] : " r
    r=${r:-$sugg}; r=${r,,}
    [[ "$r" =~ $MINIO_MAX_RE ]] && { MINIO_MAX=$r; break; }
    printf '  ..    valeur invalide, recommencer (Entrée : %s)\n' "$sugg"
  done
fi
MINIO_MAX=${MINIO_MAX:-0}
if [ "$MINIO_MAX" != "$MINIO_CUR_MAX" ]; then
  [ -n "${SET_VALUES[MINIO_MAX_SIZE]+x}" ] || SET_KEYS+=(MINIO_MAX_SIZE); SET_VALUES[MINIO_MAX_SIZE]=$MINIO_MAX
fi
if [ "$MINIO_MAX" = 0 ]; then
  warn "médias MinIO sans limite d'espace : le disque peut se remplir (--minio-max-size 500g, ou relancer le script)."
else
  n=${MINIO_MAX%[gt]}; [ "${MINIO_MAX: -1}" = t ] && n=$((n * 1024)); mx=$((n * 1024 ** 3))
  ok "espace maximal des médias : $MINIO_MAX (alerte Grafana à 80 %)"
  [ "$mx" -le "$MINIO_FREE" ] || warn "espace maximal ($MINIO_MAX) supérieur à l'espace libre ($(gib "$MINIO_FREE") Go) : le disque se remplira avant la limite."
fi
