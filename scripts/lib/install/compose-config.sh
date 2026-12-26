# shellcheck shell=bash
# scripts/install.sh — mode Compose : .env, ports, comptes, dossier des stockages.
# Chargé par scripts/install.sh, jamais lancé seul.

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
    v=$(rand_secret)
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

HOST_IP=$(detect_ip); HOST_IP=${HOST_IP:-127.0.0.1}

# Réglages : option fournie > valeur déjà en place (même vide) > défaut d'installation.
set_opt() { local k=$1 opt=$2 def=$3
  if [ -n "$opt" ]; then env_set "$k" "$opt"
  elif [ "$NEW_ENV" = 1 ] || ! env_has "$k"; then env_set "$k" "$def"; fi; }
set_opt COMPOSE_PROJECT_NAME "" mam
[ "$(env_get COMPOSE_PROJECT_NAME)" = mam ] || die "COMPOSE_PROJECT_NAME doit valoir « mam » (noms de volumes et d'image fixes)."
set_opt MAM_API_BIND "$API_BIND" 0.0.0.0
set_opt MAM_API_PORT "$API_PORT" 8000
# Adresse de rappel des workflows (briques « Attendre un événement ») : http://IP de ce serveur:port, sauf valeur
# déjà choisie (--set MAM_PUBLIC_URL=… : nom DNS, reverse proxy…).
if [ -z "$(env_get MAM_PUBLIC_URL)" ]; then env_set MAM_PUBLIC_URL "http://$HOST_IP:$(env_get MAM_API_PORT)"; fi
# Grafana : authentifié (compte admin de .env, inscription et accès anonyme désactivés) → réseau local par
# défaut. Prometheus, Alertmanager, Jaeger, exporters (sans authentification) et console MinIO restent locaux.
set_opt CONSOLES_BIND "$CONSOLES_BIND_OPT" 0.0.0.0
is_ip "$(env_get CONSOLES_BIND)" || die "CONSOLES_BIND invalide dans .env : adresse IPv4 attendue."
set_opt STORAGE_HOST_ROOT "$STORAGE_ROOT" /srv/mam/storages
env_set MINIO_DATA_DIR "$MINIO_DIR"   # vide : volume Docker (étape « Stockage des médias »)
set_opt MAM_ENV "$MAM_ENV_OPT" production
set_opt FFMPEG_MAX_CONTAINERS "$FFMPEG_MAX" 4
# Places GPU (NVENC) en plus des places CPU : option ou réponse > valeur en place > auto (6 avec un GPU, 0 sinon ; .env neuf :
# le 0 de .env.example n'est pas un choix).
if [ -n "$FFMPEG_GPU_MAX" ] || [ "$NEW_ENV" = 1 ] || [ -z "$(env_get FFMPEG_MAX_GPU_CONTAINERS)" ]; then
  env_set FFMPEG_MAX_GPU_CONTAINERS "$(gpu_places "${FFMPEG_GPU_MAX:-auto}")"
fi
# CPU par conteneur FFmpeg : option > choix mémorisé > auto. Auto : CPU du serveur ÷ places, par pas de 0,5, entre 1
# et 8 — toutes les places restent utilisables (places effectives = min(places, CPU ÷ cette valeur)), et chaque
# transcodage ou contrôle PAD va plus vite quand le serveur a plus de CPU que de places.
FFMPEG_CPUS_MODE=$(choice "$FFMPEG_CPUS_OPT" MAM_INSTALL_FFMPEG_CPUS auto)
valid_cpus "$FFMPEG_CPUS_MODE" || die "MAM_INSTALL_FFMPEG_CPUS invalide dans .env : auto ou 0.5 à 16 attendu."
if [ "$FFMPEG_CPUS_MODE" = auto ]; then FFMPEG_CPUS=$(ffmpeg_cpus_auto "$(env_get FFMPEG_MAX_CONTAINERS)"); else FFMPEG_CPUS=$FFMPEG_CPUS_MODE; fi
env_set FFMPEG_CONTAINER_CPUS "$FFMPEG_CPUS"; env_set MAM_INSTALL_FFMPEG_CPUS "$FFMPEG_CPUS_MODE"
FF_PLACES=$(awk -v c="$CPUS" -v x="$FFMPEG_CPUS" -v n="$(env_get FFMPEG_MAX_CONTAINERS)" 'BEGIN{p=int(c/x); if(p<1)p=1; if(p>n)p=n; print p}')
ok "FFmpeg : $FFMPEG_CPUS CPU par conteneur ($FFMPEG_CPUS_MODE), $FF_PLACES place(s) utilisable(s) selon les CPU sur $(env_get FFMPEG_MAX_CONTAINERS) configurée(s), $CPUS CPU sur ce serveur"
[ "$FF_PLACES" -ge "$(env_get FFMPEG_MAX_CONTAINERS)" ] || warn "--ffmpeg-cpus $FFMPEG_CPUS : seulement $FF_PLACES conteneur(s) FFmpeg simultané(s) sur $CPUS CPU (--ffmpeg-cpus auto pour garder toutes les places)."
# Capacité : processus de l'API et mémoire des services (profil --profile ou options ; sinon valeurs déjà en place).
set_opt API_WORKERS "$API_WORKERS_OPT" 2
if [ -n "$API_MEMORY_OPT" ]; then env_set API_MEMORY "${API_MEMORY_OPT,,}"
elif [ -n "$API_WORKERS_OPT" ]; then mb=$(( API_WORKERS_OPT * 512 > 1024 ? API_WORKERS_OPT * 512 : 1024 )); env_set API_MEMORY "${mb}m"
else set_opt API_MEMORY "" 1g; fi
if [ -n "$ES_HEAP_OPT" ]; then
  h=$(size_mb "$ES_HEAP_OPT")
  env_set ES_JAVA_OPTS "-Xms${h}m -Xmx${h}m"
  env_set ES_MEMORY "$((h * 2 > h + 1536 ? h * 2 : h + 1536))m"          # tas + hors tas (~0,6 Gio mesurés avec un tas de 512m) + marge
fi
if [ -n "$PG_MEMORY_OPT" ]; then
  pm=$(size_mb "$PG_MEMORY_OPT")
  env_set POSTGRES_MEMORY "${pm}m"
  env_set POSTGRES_SHARED_BUFFERS "$((pm / 4))MB"
  env_set POSTGRES_EFFECTIVE_CACHE_SIZE "$((pm * 3 / 4))MB"
else
  set_opt POSTGRES_MEMORY "" 512m
fi
if [ -n "$MINIO_MEMORY_OPT" ]; then env_set MINIO_MEMORY "${MINIO_MEMORY_OPT,,}"; else set_opt MINIO_MEMORY "" 1638m; fi
set_opt REDIS_MEMORY "" 384m
# Ressources par service (options --*-cpus / --*-memory ou réponses) ; sinon valeurs déjà en place.
for _s in "${RESOURCES[@]}"; do
  _k=${_s%%|*}; [ -z "${RES_OPT[$_k]+x}" ] || { env_set "$_k" "${RES_OPT[$_k]}"; ok "ressource $_k=${RES_OPT[$_k]} (.env)"; }
done
# Somme des limites (services principaux + conteneurs FFmpeg) comparée à la mémoire de la machine.
mem_of() { size_mb "$(env_get "$1")" 2>/dev/null || echo "$2"; }
es_mb=$(env_get ES_MEMORY); es_mb=$(size_mb "${es_mb:-2048m}" 2>/dev/null || echo 2048)
ff_mb=$(size_mb "$(env_get FFMPEG_CONTAINER_MEMORY | tr -d ' ')" 2>/dev/null || echo 768)
TOTAL_MB=$(( $(mem_of API_MEMORY 1024) + $(mem_of POSTGRES_MEMORY 512) + $(mem_of MINIO_MEMORY 1638) + $(mem_of REDIS_MEMORY 384) \
  + es_mb + ($(env_get FFMPEG_MAX_CONTAINERS) + $(env_get FFMPEG_MAX_GPU_CONTAINERS || true) + 0) * ff_mb + 2000 ))            # + services secondaires, supervision, système
if [ "$TOTAL_MB" -gt $(( MEM_MB * 9 / 10 )) ]; then
  warn "limites mémoire cumulées ≈ $TOTAL_MB Mo pour $MEM_MB Mo sur cette machine : réduisez --es-heap, --pg-memory, --minio-memory ou --ffmpeg-max."
else
  ok "capacité : API $(env_get API_WORKERS) processus, FFmpeg ≤ $(env_get FFMPEG_MAX_CONTAINERS) + $(env_get FFMPEG_MAX_GPU_CONTAINERS) sur GPU, limites mémoire cumulées ≈ $TOTAL_MB Mo / $MEM_MB Mo"
fi
set_opt INGEST_BIND "$INGEST_BIND_OPT" 127.0.0.1
set_opt MOS_BIND "$MOS_BIND_OPT" 127.0.0.1
[ -z "$INGEST_PORTS" ] || { env_set INGEST_PORT_MIN "$IP_MIN"; env_set INGEST_PORT_MAX "$IP_MAX"; }
# Adresse annoncée aux émetteurs SRT : jamais figée sur l'IP détectée (elle deviendrait fausse si l'IP change
# ou si ce .env est copié sur une autre machine). Vide = détection à chaque requête par l'API.
set_opt INGEST_PUBLIC_HOST "$PUBLIC_HOST" ""
[ "$PUBLIC_HOST_CLEAR" = 0 ] || env_set INGEST_PUBLIC_HOST ""   # réponse « auto » : détection à chaque requête
CUR_PUB=$(env_get INGEST_PUBLIC_HOST)
if [[ "$CUR_PUB" =~ ^[0-9]+(\.[0-9]+){3}$ ]] && ! ip -4 -o addr show 2>/dev/null | grep -qw "inet $CUR_PUB"; then
  warn "INGEST_PUBLIC_HOST=$CUR_PUB n'est pas une adresse de cette machine : l'adresse SRT affichée sera fausse." \
       "Videz-la (détection automatique) ou relancez avec --public-host <IP de ce serveur>."
fi
env_set DOCKER_GID "$SOCK_GID"
# Composants (choix mémorisés pour les exécutions suivantes).
env_set MAM_INSTALL_LOGS "$WITH_LOGS"; env_set MAM_INSTALL_MONITORING "$WITH_MON"
env_set MAM_INSTALL_SWAGGER "$WITH_SWAGGER"; env_set MAM_INSTALL_GPU "$GPU_MODE"
# Swagger UI /docs et /openapi.json : documentation seule, chaque appel reste authentifié.
[ "$WITH_SWAGGER" = 1 ] && env_set API_DOCS_ENABLED true || env_set API_DOCS_ENABLED false
# --no-gpu : jamais de NVENC, d'analyse OpenCL ni de Whisper sur GPU ; sinon détection réelle par job (auto, défaut).
for k in FFMPEG_NVENC FFMPEG_OPENCL FFMPEG_WHISPER_GPU; do
  if [ "$GPU_MODE" = off ]; then env_set "$k" off
  elif [ -n "$OPT_GPU" ] || ! env_has "$k"; then env_set "$k" auto; fi
done
FILES=docker-compose.yml
[ "$WITH_LOGS" = 1 ] && FILES+=:docker-compose.logs.yml
[ "$WITH_MON" = 1 ] && FILES+=:docker-compose.monitoring.yml
# Ingest MXL : option > choix mémorisé (MAM_INSTALL_MXL : chemin du domaine, ou « off ») > défaut : activé avec
# /dev/shm/mxl. Garde d'espace : la première construction de l'image MXL (SDK, Rust, vcpkg) demande ~6 Go de cache ;
# sous MXL_MIN_FREE_GB Go libres (10 par défaut) et sans image déjà construite, MXL n'est pas activé pour cette
# exécution (choix non mémorisé : il le sera à une exécution ultérieure, une fois l'espace libéré).
MXL_DEFAULT_DOMAIN=${MAM_INSTALL_MXL_DEFAULT:-/dev/shm/mxl}   # variable : tests seulement
MXL_MEM=$(env_get MAM_INSTALL_MXL)
if [ -n "$MXL_OPT" ]; then MXL_DOMAIN_CHOICE=$MXL_OPT
elif [ -n "$MXL_MEM" ]; then MXL_DOMAIN_CHOICE=$MXL_MEM
else MXL_DOMAIN_CHOICE=$MXL_DEFAULT_DOMAIN; fi
MXL_SKIPPED=""
MXL_MIN_FREE_GB=${MXL_MIN_FREE_GB:-10}
[[ "$MXL_MIN_FREE_GB" =~ ^[0-9]+$ ]] || die "MXL_MIN_FREE_GB : nombre de Go attendu."
# Mémorisé : « off » (--no-mxl) ou le chemin donné par --mxl-domain ; vide = défaut (activé, /dev/shm/mxl).
if [ -n "$MXL_OPT" ]; then env_set MAM_INSTALL_MXL "$MXL_OPT"; else env_set MAM_INSTALL_MXL "$MXL_MEM"; fi
if [ "$MXL_DOMAIN_CHOICE" != off ] && [ "${FREE_GB:-0}" -lt "$MXL_MIN_FREE_GB" ] \
   && ! docker image inspect mam-ingest-mxl:latest >/dev/null 2>&1; then
  MXL_SKIPPED="${FREE_GB:-?} Go libres sous $DOCKER_ROOT, $MXL_MIN_FREE_GB Go nécessaires pour construire l'image MXL"
  MXL_DOMAIN_CHOICE=off
fi
[ "$MXL_DOMAIN_CHOICE" = off ] && MXL_DOMAIN_CHOICE=
if [ -n "$MXL_DOMAIN_CHOICE" ]; then
  [[ "$MXL_DOMAIN_CHOICE" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "MAM_INSTALL_MXL invalide dans .env : chemin absolu attendu."
  FILES+=:docker-compose.mxl.yml
  env_set MXL_DOMAIN "$MXL_DOMAIN_CHOICE"
  # Le dossier n'est PAS créé ici : sous /dev/shm, un dossier appartenant à un utilisateur ordinaire (uid ≥ 1000)
  # est effacé par systemd-logind à la fin de sa dernière session (RemoveIPC=yes par défaut), constaté en
  # production. Docker le crée au démarrage des conteneurs, au nom de root (jamais nettoyé), et le recrée après un
  # redémarrage du serveur.
  if [ ! -d "$MXL_DOMAIN_CHOICE" ]; then
    ok "domaine MXL $MXL_DOMAIN_CHOICE : créé par Docker au démarrage (propriétaire root)"
  else
    owner=$(stat -c %u "$MXL_DOMAIN_CHOICE" 2>/dev/null || echo 0)
    case "$MXL_DOMAIN_CHOICE" in
      /dev/shm/*) if [ "$owner" -ge 1000 ] 2>/dev/null; then
          warn "domaine MXL $MXL_DOMAIN_CHOICE appartenant à l'utilisateur $owner : systemd l'efface à la fin de sa dernière session (RemoveIPC). Le donner à root : sudo chown root: $MXL_DOMAIN_CHOICE (ou le supprimer : Docker le recréera), puis docker compose up -d --no-deps --force-recreate api ingest."
          MANUAL+=("MXL : $MXL_DOMAIN_CHOICE appartient à l'utilisateur $owner et sera effacé à la fin de sa session : sudo chown root: $MXL_DOMAIN_CHOICE")
        fi ;;
    esac
  fi
  if [ -d "$MXL_DOMAIN_CHOICE" ] && [ "$(stat -f -c %T "$MXL_DOMAIN_CHOICE" 2>/dev/null)" != tmpfs ]; then
    warn "domaine MXL $MXL_DOMAIN_CHOICE hors d'un tmpfs : MXL attend un dossier en mémoire (ex. /dev/shm/mxl)."
  fi
  MANUAL+=("MXL : les fichiers du domaine $MXL_DOMAIN_CHOICE doivent être lisibles par l'utilisateur 10001 (droits, groupe ou umask de l'application qui écrit les flux). Encodage à la réception : prévoir INGEST_CPUS ≥ 4 en Full HD.")
fi
FILES+=:docker-compose.override.yml
env_set COMPOSE_FILE "$FILES"
ok "projet mam ; interface sur $(env_get MAM_API_BIND):$(env_get MAM_API_PORT) ; environnement $(env_get MAM_ENV) ; FFmpeg ≤ $(env_get FFMPEG_MAX_CONTAINERS) conteneurs"
ok "fichiers Compose : $FILES"
apply_settings "$ENV_FILE"
if [ -n "$MXL_SKIPPED" ]; then
  warn "MXL non activé pour cette exécution : $MXL_SKIPPED. Libérer de l'espace puis relancer le script (MXL sera activé), ou --no-mxl pour ne plus le proposer."
  MANUAL+=("MXL : non activé faute d'espace disque ($MXL_SKIPPED).")
else
  ok "MXL $([ -n "$MXL_DOMAIN_CHOICE" ] && echo "oui (domaine $MXL_DOMAIN_CHOICE ; première construction de l'image : 20 à 40 min)" || echo "non (--no-mxl)")"
fi
ok "logs $([ "$WITH_LOGS" = 1 ] && echo oui || echo non) ; supervision $([ "$WITH_MON" = 1 ] && echo oui || echo non) ; Swagger $([ "$WITH_SWAGGER" = 1 ] && echo oui || echo non) ; GPU $GPU_MODE"

# =========================================================================================================
step "Ports publiés (docker-compose.override.yml)"
MARK="# Généré par scripts/install.sh"
if [ -f docker-compose.override.yml ] && ! grep -q "^$MARK" docker-compose.override.yml; then
  ok "override écrit à la main conservé tel quel (vérifier qu'il publie l'api ; les autres ports restent locaux par défaut)"
  [ "$WITH_MON" = 1 ] && info "le service grafana doit exister dans COMPOSE_FILE si l'override le mentionne"
else
  {
    echo "$MARK — régénéré à chaque exécution ; pour le personnaliser, retirer cette première ligne."
    echo "# Interface et API sur le réseau (http://IP:PORT, sans TLS : ne pas rediriger vers Internet)."
    echo "# Grafana (authentifié) sur CONSOLES_BIND ; Loki, Prometheus, Jaeger, exporters, console MinIO et"
    echo "# données : boucle locale uniquement (accès : tunnel SSH ou poste local)."
    echo "services:"
    echo "  api:"
    echo "    ports: !override [\"\${MAM_API_BIND:-0.0.0.0}:\${MAM_API_PORT:-8000}:8000\"]"
    echo "  minio:"
    echo "    ports: !override [\"127.0.0.1:9001:9001\"]"
    [ "$WITH_MON" = 1 ] && { echo "  grafana:"; echo "    ports: !override [\"\${CONSOLES_BIND:-127.0.0.1}:3000:3000\"]"; }
    true
  } >docker-compose.override.yml
  CB=$(env_get CONSOLES_BIND)
  ok "override écrit : api sur $(env_get MAM_API_BIND)$( [ "$WITH_MON" = 1 ] && echo ", Grafana sur $CB") ; console MinIO, Prometheus, Jaeger, Loki non publiés"
fi
docker compose config -q || die "configuration Compose invalide (docker compose config)."
ok "configuration Compose valide"

# =========================================================================================================
# (fonctions Grafana : définies avant swarm_install, qui les utilise aussi)
if [ "$WITH_MON" = 1 ]; then
  step "Administrateur Grafana"
  GF_EXISTS=0; docker volume inspect mam_grafanadata >/dev/null 2>&1 && GF_EXISTS=1
  CUR_USER=$(env_get GRAFANA_ADMIN_USER); CUR_USER=${CUR_USER:-admin}
  # Migration : mot de passe autrefois dans .env → fichier secret (mêmes identifiants, rien ne change dans Grafana).
  OLD_ENV_PASS=$(env_get GRAFANA_ADMIN_PASSWORD)
  if [ -n "$OLD_ENV_PASS" ] && [ ! -s "$GF_SECRET" ]; then
    gf_write_secret "$OLD_ENV_PASS"; ok "mot de passe Grafana déplacé de .env vers $GF_SECRET (identifiants inchangés)"
  fi
  env_has GRAFANA_ADMIN_PASSWORD && env_del GRAFANA_ADMIN_PASSWORD; OLD_ENV_PASS=
  env_has GRAFANA_ADMIN_USER || env_set GRAFANA_ADMIN_USER "$CUR_USER"
  if [ "$GF_EXISTS" = 0 ] || [ ! -s "$GF_SECRET" ]; then
    # Première initialisation de Grafana : le compte saisi (ou aléatoire sans terminal) sera créé au démarrage.
    if [ "$GF_EXISTS" = 1 ]; then
      warn "Grafana est déjà initialisé mais son mot de passe est introuvable ($GF_SECRET) : le compte ci-dessous ne sera pris en compte qu'après « docker compose exec grafana grafana cli admin reset-admin-password --password-from-stdin » (voir docs/installation.md)."
    fi
    if gf_ask "$CUR_USER"; then
      ok "administrateur Grafana : $GF_NEW_USER (mot de passe saisi, non affiché)"
    else
      GF_NEW_USER=${GF_USER_OPT:-$CUR_USER}; GF_NEW_PASS=$(rand_secret)
      ok "administrateur Grafana : $GF_NEW_USER, mot de passe aléatoire (sans terminal ; lisible dans $GF_SECRET)"
    fi
    gf_write_secret "$GF_NEW_PASS"; env_set GRAFANA_ADMIN_USER "$GF_NEW_USER"; GF_NEW_PASS=
  else
    want=0
    if [ "$GF_RESET" = 1 ] || [ -n "$GF_USER_OPT" ] || [ -n "$GF_PASS_FILE" ]; then
      [ "$GF_RESET" = 1 ] || warn "Grafana déjà installé : --grafana-user / --grafana-password-file ignorés sans --reset-grafana-credentials (identifiants inchangés)."
      if [ "$GF_RESET" = 1 ]; then
        info "Grafana est déjà installé (compte « $CUR_USER ») : ses identifiants vont être REMPLACÉS ; les sessions ouvertes devront se reconnecter."
        confirm "remplacer le nom et le mot de passe de l'administrateur Grafana ?" && want=1
      fi
    elif [ -t 0 ] && [ "$YES" = 0 ]; then
      info "Grafana est déjà installé : administrateur « $CUR_USER », identifiants conservés."
      confirm_soft "modifier le nom ou le mot de passe de l'administrateur Grafana ?" && want=1
    else
      ok "Grafana déjà installé : administrateur « $CUR_USER », identifiants conservés"
    fi
    if [ "$want" = 1 ]; then
      [ "$START" = 1 ] || die "changement des identifiants d'un Grafana existant : la pile doit démarrer (retirer --no-start)."
      GF_OLD_USER=$CUR_USER; GF_OLD_PASS=$(cat "$GF_SECRET")
      gf_ask "$CUR_USER" || die "saisie impossible sans terminal : utiliser --grafana-password-file."
      GF_APPLY=1
      ok "nouveaux identifiants Grafana enregistrés ; appliqués à Grafana après son démarrage"
    fi
  fi
  MANUAL+=("Grafana : compte $(env_get GRAFANA_ADMIN_USER) ; mot de passe dans $ROOT/$GF_SECRET (lisible par $(id -un) seulement). Changer : scripts/install.sh --reset-grafana-credentials.")
fi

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
