# shellcheck shell=bash
# Diagnostic des services qui ne démarrent pas : cause probable reconnue dans leurs logs (ou l'erreur de la tâche
# Swarm), et remède. Bibliothèque chargée par scripts/install.sh (Compose) et scripts/swarm.sh (Swarm).
#
#   diagnose_cause MODE < LOGS     MODE : compose ou swarm ; écrit deux lignes « cause » puis « remède » pour la
#                                  première cause reconnue (rien, code 1, si aucune)
#   diagnose_excerpt < LOGS        dernières lignes d'erreur des logs (5 au plus), pour les afficher avec la cause
#
# Les logs ne sont jamais réécrits ailleurs. Aucun mot de passe n'est affiché : les messages des pilotes cités
# (psycopg, redis, elasticsearch, boto) ne contiennent que l'utilisateur, l'hôte et le port.

diagnose_cause() {
  local mode=${1:-compose} logs cause="" fix=""
  logs=$(cat)
  local svc_pg="docker compose ps postgres ; docker compose logs postgres"
  [ "$mode" = swarm ] && svc_pg="docker service ps mam_postgres --no-trunc ; docker service logs mam_postgres"
  has() { grep -Eqi -- "$1" <<<"$logs"; }
  if has 'password authentication failed for user'; then
    cause="PostgreSQL refuse le mot de passe de l'application : il ne correspond plus à celui de la base. PostgreSQL garde le mot de passe fixé à la création de son volume (pgdata) ; changer le .env ou régénérer les secrets ne le modifie pas."
    if [ "$mode" = swarm ]; then
      fix="aligner la base sur le secret actuel : scripts/pg-password.sh (sur le nœud data), puis docker service update --force mam_api ; ou remettre les secrets d'origine : supprimer les secrets mam_*, puis scripts/swarm.sh secrets --from-env ANCIEN.env et redéployer."
    else
      fix="aligner la base sur le .env actuel : scripts/pg-password.sh, puis docker compose up -d ; ou remettre dans .env le POSTGRES_PASSWORD / DATABASE_URL d'origine."
    fi
  elif has 'role "[^"]+" does not exist|database "[^"]+" does not exist'; then
    cause="rôle ou base PostgreSQL absent : le volume pgdata a été créé avec un autre POSTGRES_USER / POSTGRES_DB."
    fix="remettre les valeurs d'origine de POSTGRES_USER / POSTGRES_DB (et DATABASE_URL), ou restaurer une sauvegarde (scripts/backup.sh)."
  elif has 'could not translate host name "postgres"|connection to server at .*(Connection refused|timeout expired|No route to host)|server closed the connection unexpectedly'; then
    cause="PostgreSQL injoignable (service arrêté, en cours de démarrage, ou réseau entre les conteneurs)."
    fix="état et logs de PostgreSQL : $svc_pg"
  elif has "Can't locate revision|Multiple head revisions|alembic\.util\.exc|FAILED: "; then
    cause="migration de la base en échec (version du code et de la base incompatibles)."
    fix="relancer les migrations et lire leur erreur : $([ "$mode" = swarm ] && echo 'scripts/swarm.sh migrate' || echo 'docker compose run --rm api alembic upgrade head') ; ne jamais revenir à une image plus ancienne que la base."
  elif has 'Error -?[0-9]+ connecting to redis|redis\.exceptions\.(ConnectionError|TimeoutError)'; then
    cause="Redis injoignable."
    fix="$([ "$mode" = swarm ] && echo 'docker service ps mam_redis --no-trunc ; docker service logs mam_redis' || echo 'docker compose ps redis ; docker compose logs redis')"
  elif has 'security_exception|AuthenticationException|unable to authenticate user \[elastic\]'; then
    cause="Elasticsearch refuse le mot de passe (ES_PASSWORD / secret es_password différent de celui du volume esdata)."
    fix="remettre le mot de passe d'origine (ES_PASSWORD du .env, ou secret mam_es_password), ou le redéfinir dans Elasticsearch (elasticsearch-reset-password -u elastic -i)."
  elif has 'InvalidAccessKeyId|SignatureDoesNotMatch'; then
    cause="MinIO refuse les identifiants S3 (S3_ACCESS_KEY / S3_SECRET_KEY différents de ceux avec lesquels MinIO a démarré)."
    fix="redémarrer MinIO pour qu'il relise ses identifiants ($([ "$mode" = swarm ] && echo 'docker service update --force mam_minio' || echo 'docker compose up -d --force-recreate minio')), puis le service en échec."
  elif has 'Illegal instruction|SIGILL'; then
    cause="instruction CPU non prise en charge : l'image a été compilée pour un processeur plus récent que celui du nœud (ex. AVX2 absent)."
    fix="reconstruire l'image pour le plus ancien processeur du cluster (MXL : argument MXL_TARGET_ARCH=x86-64-v2 du Dockerfile, défaut), puis redéployer."
  elif has 'OOMKilled|exit code 137|MemoryError|Cannot allocate memory|out of memory'; then
    cause="mémoire insuffisante : le conteneur a été arrêté à sa limite mémoire."
    fix="augmenter la limite du service (scripts/install.sh --api-memory, --pg-memory, --es-heap…) ou réduire --api-workers / --ffmpeg-max."
  elif has 'address already in use|port is already allocated'; then
    cause="port déjà utilisé sur l'hôte par un autre programme ou conteneur."
    fix="trouver l'occupant (sudo ss -ltnup | grep PORT) ou changer de port (scripts/install.sh --api-port, --consoles-bind…)."
  elif has 'No such image|pull access denied|manifest unknown|image .* could not be (found|accessed)'; then
    cause="image absente sur le nœud qui doit lancer le service (tag MAM_TAG non construit, ou non copié sur le worker)."
    fix="$([ "$mode" = swarm ] && echo 'scripts/swarm.sh build (même MAM_TAG que le déploiement), ou scripts/swarm.sh push-images USER@WORKER' || echo 'scripts/install.sh (sans --no-build)')."
  elif has 'no suitable node'; then
    cause="aucun nœud ne peut accueillir le service (étiquette de placement absente, ou réservations CPU / mémoire trop grandes)."
    fix="scripts/swarm.sh status (étiquettes des nœuds) ; scripts/swarm.sh label NŒUD … ; détail : docker service ps SERVICE --no-trunc."
  elif has "secret not found|/run/secrets/[A-Za-z_]+'?: No such file|Permission denied: '/run/secrets"; then
    cause="secret manquant ou illisible."
    fix="$([ "$mode" = swarm ] && echo 'scripts/swarm.sh secrets (crée les secrets manquants), puis redéployer' || echo 'scripts/install.sh (recrée les fichiers de secrets/)')."
  elif has 'No space left on device'; then
    cause="disque plein."
    fix="df -h ; docker system df ; libérer de la place (docker image prune, docker builder prune)."
  else
    return 1
  fi
  printf '%s\n%s\n' "$cause" "$fix"
}

diagnose_excerpt() {   # lignes d'erreur hors pile d'appels (lignes indentées, renvois « The above exception… »)
  grep -E '^[^[:space:]]' \
    | grep -Ei 'error|erreur|fatal|refused|failed|denied|illegal|killed|no such|not found' \
    | grep -Evi 'level"?: ?"?(info|debug)|^The above exception|^During handling|^\(Background on this error' \
    | tail -n 3 | cut -c1-300 || true
}
