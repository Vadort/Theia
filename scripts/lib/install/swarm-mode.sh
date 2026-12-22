# shellcheck shell=bash
# scripts/install.sh — choix entre Docker Compose et Docker Swarm.
# Chargé par scripts/install.sh, jamais lancé seul.

# --- Docker Swarm : détection et proposition du mode réplicas ----------------------------------------------
# Jamais de bascule silencieuse : --swarm, ou accord en interactif. Avec --yes sans --swarm : Compose.
read -r SW_STATE SW_MANAGER SW_NODES <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}} {{.Swarm.Nodes}}' 2>/dev/null || echo "inactive false 0")"
# --worker : deux nœuds. SSH vérifié d'abord (clé, sans mot de passe) ; cluster créé sur ce serveur s'il n'en a pas.
if [ -n "$WORKER_OPT" ]; then
  for _w in "${WORKERS[@]}"; do
    wsh_to "$_w" true 2>/dev/null || die "--worker : SSH vers $_w impossible sans mot de passe (compte ${SUDO_USER:-$(id -un)}). Installer une clé : ssh-copy-id $_w ; tester : ssh -o BatchMode=yes $_w true"
    ok "worker $_w joignable par SSH (clé)"
  done
  if [ "$SW_STATE" != active ] && [ "$CHECK_ONLY" != 1 ]; then
    whost=${WORKER_OPT#*@}
    wip=$(getent ahostsv4 "$whost" 2>/dev/null | awk 'NR==1 {print $1}'); wip=${wip:-$whost}
    adv=$(ip -4 route get "$wip" 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1)
    [ -n "$adv" ] || die "--worker : adresse de ce serveur vers $whost introuvable (ip route get $wip)"
    printf '\n  Aucun cluster Swarm sur ce serveur : il sera créé (manager, adresse %s) puis %s le rejoindra.\n' "$adv" "$WORKER_OPT"
    confirm "Initialiser Docker Swarm sur ce serveur (docker swarm init --advertise-addr $adv) ?" \
      || die "--worker : cluster Swarm non créé (refus). Rien n'a été modifié."
    docker swarm init --advertise-addr "$adv" >/dev/null || die "docker swarm init en échec"
    ok "cluster Swarm créé (manager $adv)"
    read -r SW_STATE SW_MANAGER SW_NODES <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}} {{.Swarm.Nodes}}' 2>/dev/null || echo "inactive false 0")"
  fi
fi
MODE=compose
if [ "$SW_STATE" = active ]; then
  if [ "$SW_MANAGER" != true ]; then
    [ "$MODE_OPT" = swarm ] && die "ce nœud Swarm n'est pas un manager : lancer l'installation sur un nœud manager."
    info "nœud worker d'un cluster Swarm : installation Compose (le mode Swarm se lance depuis un nœud manager)."
  elif [ "$MODE_OPT" = swarm ]; then MODE=swarm
  elif [ "$MODE_OPT" = compose ]; then info "cluster Swarm détecté ($SW_NODES nœud(s)) : installation Compose demandée (--compose)."
  elif docker stack ls --format '{{.Name}}' 2>/dev/null | grep -qx mam; then
    die "la pile Swarm « mam » est déjà déployée : relancer avec --swarm pour la mettre à jour (ou --compose après scripts/swarm.sh rm)."
  elif [ "$CHECK_ONLY" = 1 ]; then
    info "cluster Swarm détecté ($SW_NODES nœud(s), manager) : --swarm pour installer Theia en mode Swarm avec réplicas."
  elif [ "$YES" = 1 ] || [ ! -t 0 ]; then
    warn "cluster Swarm détecté ($SW_NODES nœud(s)) : installation Compose. Pour des réplicas (API répartie par le maillage de routage), relancer avec --swarm."
  else
    printf '\n  Cluster Docker Swarm détecté (%s nœud(s), ce nœud est manager).\n' "$SW_NODES"
    printf '  Mode Swarm : API en %s réplicas répartis par le maillage de routage, mises à jour sans coupure,\n' "${REPLICAS_OPT:-2}"
    printf '  secrets Swarm. Mode Compose : une instance de chaque service sur ce serveur.\n'
    r=""; read -r -p "  ?     Installer Theia en mode Swarm avec réplicas ? [o/N] " r
    [[ "$r" =~ ^[oOyY] ]] && MODE=swarm
  fi
elif [ "$MODE_OPT" = swarm ] && [ -n "$HTTPS_OPT" ] && [ "$HTTPS_OPT" != off ] && [ "$CHECK_ONLY" = 0 ]; then
  # Production (Traefik) sans cluster ni worker : Swarm à un nœud créé sur ce serveur, après accord.
  adv=$(detect_ip)
  [ -n "$adv" ] || die "production : adresse de ce serveur introuvable (ip route) ; docker swarm init --advertise-addr IP, puis relancer."
  printf '\n  Production (HTTPS par Traefik) : Docker Swarm requis, aucun cluster sur ce serveur (nœud unique, adresse %s).\n' "$adv"
  confirm "Initialiser Docker Swarm sur ce serveur (docker swarm init --advertise-addr $adv) ?" \
    || die "production : cluster Swarm non créé (refus). Rien n'a été modifié."
  docker swarm init --advertise-addr "$adv" >/dev/null || die "docker swarm init en échec"
  ok "cluster Swarm créé (manager $adv)"
  MODE=swarm
  read -r SW_STATE SW_MANAGER SW_NODES <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}} {{.Swarm.Nodes}}' 2>/dev/null || echo "inactive false 0")"
elif [ "$MODE_OPT" = swarm ]; then
  die "--swarm : aucun cluster Swarm actif sur ce nœud (docker swarm init, puis docs/deployment.md)."
fi
