# shellcheck shell=bash
# scripts/swarm.sh stop-cluster / start-cluster : défaire le cluster Swarm en gardant les données, puis le recréer.
# Chargé par scripts/swarm.sh, jamais lancé seul.
#
# Quitter un cluster efface ses secrets (mots de passe des données, clé de chiffrement) et Docker ne les relit pas : ils
# sont enregistrés AVANT, depuis les conteneurs en service. Dossier 0700, jamais versionné, à copier en lieu sûr :
#   secrets.env   valeurs des secrets (mêmes noms de variables que « secrets --from-env »)
#   state         adresse, version, options, rôles des nœuds, empreinte des secrets enregistrés
#   cert.pem, key.pem   certificat HTTPS fourni par l'administrateur (un certificat auto-signé est refait)
CLUSTER_DIR=${MAM_CLUSTER_DIR:-secrets/cluster}

state_get() { sed -n "s/^$1=//p" "$CLUSTER_DIR/state" 2>/dev/null | head -n1; }
service_exists() { docker service inspect "${STACK}_$1" >/dev/null 2>&1; }
# Un secret Swarm est immuable : mêmes identifiants, mêmes valeurs.
secrets_id() { docker secret ls --format '{{.ID}}' | sort | sha256sum | cut -c1-32; }

live_secret() {   # valeur en service, lue dans un conteneur de la pile : ce nœud, puis les workers
  local v w
  v=$(stack_secret_value "$1") && { printf '%s' "$v"; return 0; }
  for w in $(workers); do
    v=$(rsh "$w" "for c in \$(docker ps -q --filter label=com.docker.stack.namespace=$STACK --filter status=running); do
      v=\$(docker exec \$c cat /run/secrets/$1 2>/dev/null) && [ -n \"\$v\" ] && { printf '%s' \"\$v\"; exit 0; }; done; exit 1" 2>/dev/null) \
      && [ -n "$v" ] && { printf '%s' "$v"; return 0; }
  done
  return 1
}

check_cluster_nodes() {   # rien d'autre que Theia sur ce cluster, et chaque nœud joignable
  local state manager self other known w name n
  read -r state manager <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}}')"
  [ "$state" = active ] || die "aucun cluster Swarm sur ce serveur : rien à défaire"
  [ "$manager" = true ] || die "à lancer sur le manager du cluster"
  other=$(docker service ls -q | sort | tr '\n' ' '); known=$(docker service ls -q --filter "label=com.docker.stack.namespace=$STACK" | sort | tr '\n' ' ')
  [ "$other" = "$known" ] || die "d'autres services que Theia tournent sur ce cluster (docker service ls) : le défaire les effacerait. Pour arrêter Theia seul : scripts/swarm.sh rm"
  self=$(docker info --format '{{.Name}}'); known=" $self "
  for w in $(workers); do
    name=$(rsh "$w" "docker info --format '{{.Name}}'" 2>/dev/null) || die "worker $w injoignable par SSH : rien n'a été arrêté"
    known+="$name "
  done
  for n in $(docker node ls --format '{{.Hostname}}'); do
    [[ "$known" == *" $n "* ]] || die "nœud « $n » absent de MAM_WORKERS : l'y ajouter, ou le retirer du cluster (docker node rm $n)"
  done
}

save_cluster() {   # secrets et réglages du cluster dans $CLUSTER_DIR ; ne modifie rien d'autre
  local tmp=$CLUSTER_DIR/secrets.env.new pair name var value missing="" kind env=local options="" cert n labels role r
  ( umask 077; mkdir -p "$CLUSTER_DIR" ) && chmod 700 "$CLUSTER_DIR" && [ -w "$CLUSTER_DIR" ] || die "$PWD/$CLUSTER_DIR non inscriptible"
  umask 077; : >"$tmp"
  for pair in "${SECRETS[@]}"; do
    name=${pair%%:*}; var=${pair#*:}
    if value=$(live_secret "$name"); then
      [[ "$value" != *$'\n'* ]] || die "secret $name sur plusieurs lignes : non pris en charge"
      printf '%s=%s\n' "$var" "$value" >>"$tmp"
      [ "$(sed -n "s/^$var=//p" "$tmp")" = "$value" ] || die "secret $name mal enregistré dans $tmp"
    else
      case "$name" in
        # Sans lien avec les données : recréés au besoin (supervision non déployée).
        grafana_admin_password|es_monitor_password|pg_monitor_password) log "note : $name non utilisé en ce moment, sera recréé" ;;
        *) missing+=" $name" ;;
      esac
    fi
  done
  if [ -n "$missing" ]; then
    rm -f "$tmp"
    die "secrets illisibles :$missing. Theia doit tourner pour les enregistrer (scripts/swarm.sh deploy local|prod). Rien n'a été arrêté"
  fi
  if service_exists traefik; then
    env=prod
    cert=$(docker service inspect "${STACK}_traefik" --format '{{range .Spec.TaskTemplate.ContainerSpec.Secrets}}{{.SecretName}} {{end}}' | tr ' ' '\n' | grep tls_cert | head -n1 || true)
    kind=$(secret_label "${cert:-mam_tls_cert}" mam.tls)
    rm -f "$CLUSTER_DIR/cert.pem" "$CLUSTER_DIR/key.pem"
    if [ "$kind" != self-signed ]; then
      { live_secret tls_cert && echo; } >"$CLUSTER_DIR/cert.pem" && { live_secret tls_key && echo; } >"$CLUSTER_DIR/key.pem" \
        || die "certificat HTTPS illisible dans Traefik : rien n'a été arrêté"
    fi
  fi
  service_exists loki || options+=" --no-logs"
  service_exists grafana || options+=" --no-monitoring"
  {
    echo "# Écrit par scripts/swarm.sh stop-cluster, relu par start-cluster."
    echo "address=$(docker info --format '{{.Swarm.NodeAddr}}')"
    echo "env=$env"
    echo "options=${options# }"
    echo "tag=$(docker service inspect "${STACK}_api" --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' | sed 's/@.*//; s/.*://')"
    echo "secrets=$(secrets_id)"
    for n in $(docker node ls --format '{{.Hostname}}'); do
      labels=$(docker node inspect "$n" --format '{{json .Spec.Labels}}'); r=""
      for role in data app media ingest replica; do [[ "$labels" != *"\"mam.$role\":\"true\""* ]] || r+=" $role"; done
      echo "node=$n$r"
    done
  } >"$CLUSTER_DIR/state.new"
  # Version précédente gardée si les valeurs diffèrent : elle peut correspondre à une sauvegarde plus ancienne.
  if [ -s "$CLUSTER_DIR/secrets.env" ] && ! cmp -s "$tmp" "$CLUSTER_DIR/secrets.env"; then
    mv "$CLUSTER_DIR/secrets.env" "$CLUSTER_DIR/secrets.env.$(date +%Y%m%d%H%M%S)"
  fi
  mv "$tmp" "$CLUSTER_DIR/secrets.env"; mv "$CLUSTER_DIR/state.new" "$CLUSTER_DIR/state"
  if [ "$(id -u)" = 0 ] && [ -n "${SUDO_USER:-}" ]; then chown -R "$SUDO_USER" "$CLUSTER_DIR"; fi
  log "OK secrets et réglages du cluster enregistrés : $PWD/$CLUSTER_DIR"
}

cmd_stop_cluster() {
  local yes=0 w i left r
  case "${1:-}" in "") ;; --yes) yes=1 ;; *) die "stop-cluster : seule option, --yes" ;; esac
  check_cluster_nodes
  if [[ "$(replica_host)" && "$(db_exec postgres-replica status 2>/dev/null)" == principale* ]]; then
    die "la base principale est sur le worker : scripts/swarm.sh db-switchover d'abord. Rien n'a été arrêté"
  fi
  if service_exists api; then save_cluster
  elif [ -s "$CLUSTER_DIR/secrets.env" ] && [ "$(state_get secrets)" = "$(secrets_id)" ]; then log "OK secrets déjà enregistrés (reprise)"
  else die "Theia est arrêté et ses secrets ne sont pas enregistrés : la redémarrer (scripts/swarm.sh deploy local|prod), puis relancer"; fi
  if [ "$yes" = 0 ]; then
    [ -t 0 ] || die "sans terminal : ajouter --yes"
    echo "Theia va s'arrêter et le cluster être défait. Enregistrements et encodages en cours sont interrompus ; les données restent."
    read -r -p "Continuer ? [o/N] " r; [[ "$r" =~ ^[oOyY] ]] || die "annulé : rien n'a été arrêté"
  fi
  cmd_rm
  for i in $(seq 1 60); do
    left=0
    for w in "" $(workers); do
      r=$(run_on "$w" "docker ps -q --filter label=com.docker.stack.namespace=$STACK") || die "${w:-ce nœud} ne répond plus : cluster gardé, relancer la commande"
      left=$((left + $(printf '%s' "$r" | grep -c . || true)))
    done
    [ "$left" -gt 0 ] || break
    sleep "${MAM_CLUSTER_POLL:-2}"
  done
  [ "$left" = 0 ] || die "$left conteneur(s) de Theia ne s'arrêtent pas (docker ps) : cluster gardé, relancer la commande"
  for w in $(workers); do
    run_on "$w" '[ "$(docker info --format "{{.Swarm.LocalNodeState}}")" = inactive ] || docker swarm leave >/dev/null' || die "$w n'a pas quitté le cluster"
    log "OK $w a quitté le cluster"
  done
  docker swarm leave --force >/dev/null || die "docker swarm leave en échec sur ce serveur"
  log "OK cluster défait ; médias, bases et images gardés. Copier $PWD/$CLUSTER_DIR en lieu sûr ; pour relancer : scripts/swarm.sh start-cluster"
}

apply_roles() {   # apply_roles NŒUD : mêmes rôles qu'avant l'arrêt
  local role roles
  roles=" $(sed -n "s/^node=$1 //p" "$CLUSTER_DIR/state") "
  for role in data app media ingest replica; do
    if [[ "$roles" == *" $role "* ]]; then cmd_label "$1" "$role"; else cmd_unlabel "$1" "$role" >/dev/null; fi
  done
}

cmd_start_cluster() {
  local addr="" env tag state manager self w name pair ref value options
  case "${1:-}" in "") ;; --advertise-addr) addr=${2:?adresse IP de ce serveur} ;; *) die "start-cluster : seule option, --advertise-addr IP" ;; esac
  [ -r "$CLUSTER_DIR/secrets.env" ] && [ -r "$CLUSTER_DIR/state" ] \
    || die "$PWD/$CLUSTER_DIR absent ou illisible (écrit par stop-cluster) : le remettre depuis sa copie. Secrets gardés ailleurs : docs/deployment.md, « Arrêter et relancer le cluster »"
  env=$(state_get env); tag=$(state_get tag); [ -n "$addr" ] || addr=$(state_get address)
  valid_ipv4 "$addr" || die "adresse du serveur invalide : « $addr » (--advertise-addr IP)"
  self=$(docker info --format '{{.Name}}')
  grep -qE "^node=$self( |$)" "$CLUSTER_DIR/state" || die "ce serveur ($self) ne faisait pas partie du cluster enregistré dans $CLUSTER_DIR/state"
  # Même version qu'à l'arrêt : le code du dépôt a pu avancer sans que ses images existent.
  if [ -z "${MAM_TAG:-}" ] && [ -n "$tag" ] && docker image inspect "${MAM_REGISTRY:-}mam-runtime:$tag" >/dev/null 2>&1; then export MAM_TAG=$tag; fi
  load_env "$env"
  docker image inspect "$MAM_IMAGE_RUNTIME" >/dev/null 2>&1 || [ -n "${MAM_REGISTRY:-}" ] || die "image $MAM_IMAGE_RUNTIME absente : scripts/swarm.sh build, puis relancer"
  for w in $(workers); do rsh "$w" true 2>/dev/null || die "worker $w injoignable par SSH : rien n'a été démarré"; done

  read -r state manager <<< "$(docker info --format '{{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}}')"
  if [ "$state" != active ]; then
    ip -4 -o addr show | grep -qF " $addr/" || die "ce serveur n'a plus l'adresse $addr : --advertise-addr NOUVELLE_IP"
    docker swarm init --advertise-addr "$addr" >/dev/null || die "docker swarm init en échec"
    log "OK cluster recréé (manager $addr)"
  else [ "$manager" = true ] || die "ce serveur est worker d'un autre cluster : docker swarm leave d'abord"; fi

  cmd_secrets --from-env "$CLUSTER_DIR/secrets.env"
  for pair in "${SECRETS[@]}"; do   # secret renommé (rotation) : MAM_SECRET_NOM dans les réglages
    ref=MAM_SECRET_${pair%%:*}; ref=${ref^^}; name=${!ref:-}
    [ -n "$name" ] && ! docker secret inspect "$name" >/dev/null 2>&1 || continue
    value=$(sed -n "s/^${pair#*:}=//p" "$CLUSTER_DIR/secrets.env"); [ -n "$value" ] || die "${pair#*:} absent de $CLUSTER_DIR/secrets.env"
    printf '%s' "$value" | docker secret create --label mam=true "$name" - >/dev/null || die "secret $name non créé"
    log "créé : $name"
  done
  if [ "$env" = prod ] && [ -s "$CLUSTER_DIR/cert.pem" ] && ! docker secret inspect "${MAM_SECRET_TLS_CERT:-mam_tls_cert}" >/dev/null 2>&1; then
    tls_store "$CLUSTER_DIR/cert.pem" "$CLUSTER_DIR/key.pem" provided
  fi
  apply_roles "$self"
  for w in $(workers); do
    name=$(cmd_join "$w" | tail -n1) || die "$w n'a pas rejoint le cluster : corriger, puis relancer (le travail fait est gardé)"
    log "OK $w a rejoint le cluster"
    if grep -qE "^node=$name( |$)" "$CLUSTER_DIR/state"; then apply_roles "$name"; fi
  done
  read -ra options <<< "$(state_get options)"
  cmd_deploy "$env" "${options[@]}"
  log "OK Theia est relancé (version $MAM_TAG)"
}
