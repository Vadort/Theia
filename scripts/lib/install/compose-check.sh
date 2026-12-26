# shellcheck shell=bash
# scripts/install.sh — mode Compose : vérification et résumé final.
# Chargé par scripts/install.sh, jamais lancé seul.

# =========================================================================================================
step "Vérification"
PORT=$(env_get MAM_API_PORT); BASE="http://127.0.0.1:$PORT"
[ "$(env_get MAM_API_BIND)" = 0.0.0.0 ] || [ "$(env_get MAM_API_BIND)" = 127.0.0.1 ] || BASE="http://$(env_get MAM_API_BIND):$PORT"
curl -fsS "$BASE/health" >/dev/null && ok "/health" || die "/health ne répond pas sur $BASE."
READY=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/ready")
[ "$READY" = 200 ] && ok "/ready (base, Redis, stockage objet)" || warn "/ready répond $READY (curl $BASE/ready pour le détail)."
NOTRUN=$(docker compose ps --format '{{.Service}} {{.State}}' | awk '$2 != "running" {print $1}' | tr '\n' ' ')
[ -z "$NOTRUN" ] && ok "tous les services tournent" || warn "services arrêtés : $NOTRUN"
SETUP=$(curl -fsS "$BASE/setup/status" 2>/dev/null || echo '{}')

# =========================================================================================================
PUB=$(env_get MAM_API_BIND); [ "$PUB" = 0.0.0.0 ] && PUB=$HOST_IP
printf '\n\033[1mTheia est installé.\033[0m  Interface : http://%s:%s/\n' "$PUB" "$PORT"
if [[ "$SETUP" == *'"needs_setup":true'* ]]; then
  printf '  → Premier démarrage : ouvrir http://%s:%s/#/setup pour créer le compte administrateur.\n' "$PUB" "$PORT"
  printf "    (page disponible uniquement tant qu'aucun administrateur n'existe ; aucun mot de passe par défaut)\n"
  # Code d'installation : prouve que la personne qui crée le premier administrateur a accès au serveur.
  CODE=$(docker compose exec -T api python -m mam.cli setup-code 2>/dev/null || true)
  if [ -n "$CODE" ]; then printf "    Code d'installation à saisir sur cette page : %s\n" "$CODE"
  else printf "    Code d'installation : docker compose exec api python -m mam.cli setup-code\n"; fi
fi
DOCS_OK=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/docs" || true)
printf '\nAccès :\n'
printf '  - Interface        http://%s:%s/\n' "$PUB" "$PORT"
if [ "$WITH_SWAGGER" = 1 ]; then
  printf '  - Swagger (API)    http://%s:%s/docs   (schéma : /openapi.json ; chaque appel exige une connexion)%s\n' "$PUB" "$PORT" \
    "$([ "$DOCS_OK" = 200 ] || echo " — ATTENTION : /docs répond $DOCS_OK")"
fi
if [ "$WITH_LOGS" = 1 ] || [ "$WITH_MON" = 1 ]; then
  CB=$(env_get CONSOLES_BIND); CH=127.0.0.1
  case "$CB" in 0.0.0.0) CH=$HOST_IP ;; 127.0.0.1) ;; *) CH=$CB ;; esac
  [ "$WITH_MON" = 1 ] && printf '  - Grafana          http://%s:3000  compte %s, mot de passe défini à l'"'"'installation (%s) ; tableaux de bord et alertes provisionnés\n' "$CH" "$(env_get GRAFANA_ADMIN_USER)" "$GF_SECRET"
  [ "$WITH_MON" = 1 ] && [ "$WITH_LOGS" = 1 ] && printf '  - Logs             http://%s:3000/d/mam-logs  (Grafana, « Theia — Logs » : service, niveau, environnement, texte ; rétention %s j)\n' "$CH" "$(env_get LOGS_RETENTION_DAYS)"
  if [ "$CB" = 127.0.0.1 ]; then
    T=""; [ "$WITH_MON" = 1 ] && T+=" -L 3000:127.0.0.1:3000"
    printf '    Consoles sur la boucle locale du serveur (--consoles-bind 127.0.0.1) ; depuis un poste : ssh%s %s@%s\n' "$T" "$(id -un)" "$PUB"
  else
    for pc in "3000:grafana:$WITH_MON"; do
      IFS=: read -r cp cs cw <<<"$pc"; [ "$cw" = 1 ] || continue
      code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$cp/" || true)
      case "$code" in 200|302|401) ;; *) warn "$cs ne répond pas sur le port $cp (code $code) : docker compose logs $cs" ;; esac
    done
    [ "$WITH_MON" = 1 ] && MANUAL+=("Pare-feu : Grafana (3000/tcp) est ouvert au réseau local, sans TLS ; ne l'autoriser que depuis le réseau local, jamais depuis Internet (ou --consoles-bind 127.0.0.1).")
  fi
fi
case "$GPU_STATE:$NVENC_RESULT" in
  off:*) printf '  - Transcodage      CPU (--no-gpu)\n' ;;
  *:OUI*) printf '  - Transcodage      GPU NVIDIA vérifié (NVENC, décodage NVDEC et filtres CUDA des sources 4:2:0), retour au CPU automatique\n' ;;
  *) printf '  - Transcodage      CPU (aucun GPU NVIDIA utilisable)\n' ;;
esac
case "$GPU_STATE:$OPENCL_RESULT" in
  off:*) printf '  - Contrôle PAD     EBU R 103 sur CPU (--no-gpu)\n' ;;
  *:OUI*) printf '  - Contrôle PAD     EBU R 103 sur GPU NVIDIA (OpenCL) vérifié, retour au CPU automatique\n' ;;
  *) printf '  - Contrôle PAD     EBU R 103 sur CPU (aucun GPU OpenCL utilisable)\n' ;;
esac
case "$GPU_STATE:$CUDA_RESULT" in
  off:*) printf '  - Transcription    indisponible (--no-gpu ; Whisper exige un GPU NVIDIA)\n' ;;
  *:OUI*) printf '  - Transcription    Whisper sur GPU NVIDIA (CUDA) vérifiée\n' ;;
  *) printf '  - Transcription    indisponible (Whisper exige un GPU NVIDIA détecté)\n' ;;
esac
printf '  - FFmpeg           %s CPU par conteneur, %s place(s) (réglable : --ffmpeg-cpus ; Paramètres → Contrôle PAD)\n' \
  "$(env_get FFMPEG_CONTAINER_CPUS)" "$FF_PLACES"
printf '\nÀ faire à la main :\n'
[ "$(env_get MAM_API_BIND)" = 0.0.0.0 ] && MANUAL+=("Pare-feu : autoriser $PORT/tcp depuis le réseau local seulement (non fait par le script). Pas de TLS : ne pas exposer à Internet.")
[ "$(env_get INGEST_BIND)" = 0.0.0.0 ] && MANUAL+=("Directs : ouvrir au pare-feu $(env_get INGEST_PORT_MIN)-$(env_get INGEST_PORT_MAX)/udp (SRT) et, si RTMP sert, $(v=$(env_get INGEST_RTMP_PORT_MIN); echo "${v:-1935}")-$(v=$(env_get INGEST_RTMP_PORT_MAX); echo "${v:-1938}")/tcp (RTMP non chiffré : réseau interne seulement).")
[ "$(env_get MOS_BIND)" = 0.0.0.0 ] && MANUAL+=("Rédaction (MOS) : ouvrir 10540-10541/tcp au pare-feu pour la seule adresse du logiciel de rédaction, puis la déclarer dans Paramètres → Échanges. MOS n'est pas chiffré.")
if docker volume inspect mam_filebeatdata >/dev/null 2>&1; then
  MANUAL+=("Ancienne pile de logs Elastic : données conservées. Inventaire : scripts/elastic-logs-cleanup.sh ; suppression (anciens logs, index Kibana) : --apply ; volume mam_filebeatdata (positions de Filebeat) : docker volume rm mam_filebeatdata.")
fi
MANUAL+=("Sauvegardes de la base : copie locale chaque nuit par défaut (/srv/DB_PGSQL/BACKUP) ; ajouter une destination ailleurs dans Paramètres → « Sauvegardes de la base » ; les médias MinIO : scripts/backup.sh --with-media.")
MANUAL+=("Alertes (panne de Theia, sauvegarde en échec, fichier abîmé…) : désactivées par défaut ; choisir courriel ou Matrix, puis les activer dans Paramètres → Notifications.")
MANUAL+=("Copier .env en lieu sûr (gestionnaire de secrets) : sans lui, la base et les médias sont inaccessibles.")
for m in "${MANUAL[@]}"; do printf '  - %s\n' "$m"; done
if [ "${#WARNINGS[@]}" -gt 0 ]; then printf '\nAvertissements :\n'; for w in "${WARNINGS[@]}"; do printf '  - %s\n' "$w"; done; fi
