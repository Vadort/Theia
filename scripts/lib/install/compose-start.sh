# shellcheck shell=bash
# scripts/install.sh — mode Compose : images, démarrage, comptes, essais du GPU.
# Chargé par scripts/install.sh, jamais lancé seul.

# =========================================================================================================
if [ "$BUILD" = 1 ]; then
  step "Construction des images (premier passage : 10 à 20 min, compilation de bmx incluse)"
  docker compose build --pull || die "construction échouée (voir la sortie ci-dessus ; espace disque : df -h $DOCKER_ROOT)."
  docker image inspect mam-transcoder:latest >/dev/null 2>&1 || die "image mam-transcoder:latest absente après construction (image des jobs FFmpeg)."
  ok "images construites (mam-api, mam-indexer, mam-transcoder, mam-storage-mounter…)"
  docker builder prune -f >/dev/null 2>&1 && info "cache de construction inutilisé libéré"
fi

# =========================================================================================================
step "Démarrage (migrations de la base appliquées par l'api)"
compose_diagnosis() {  # compose_diagnosis SERVICE : extrait des logs, cause probable et remède (code 1 : inconnue)
  local s=$1 logs d line
  logs=$(docker compose logs --tail 80 --no-log-prefix "$s" 2>&1 || true)
  while IFS= read -r line; do [ -n "$line" ] && printf '        | %s\n' "$line"; done < <(diagnose_excerpt <<<"$logs")
  if d=$(diagnose_cause compose <<<"$logs"); then
    printf '  cause probable : %s\n  remède : %s\n' "$(sed -n 1p <<<"$d")" "$(sed -n 2p <<<"$d")"
    return 0
  fi
  printf '  cause non reconnue : docker compose logs %s\n' "$s"; return 1
}
wait_healthy() {  # wait_healthy SERVICE SECONDES ; 2 : redémarre en boucle pour une cause reconnue (affichée)
  local s=$1 t=$2 i st c reported=0
  for ((i = 0; i < t; i += 3)); do
    c=$(docker compose ps -q "$s" 2>/dev/null | head -n1)
    st=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$c" 2>/dev/null || echo absent)
    [ "$st" = healthy ] && return 0
    # Plantage en boucle (3 redémarrages) : inutile d'attendre la fin du délai si la cause est reconnue.
    if [ $reported = 0 ] && [ "$(docker inspect -f '{{.RestartCount}}' "$c" 2>/dev/null || echo 0)" -ge 3 ]; then
      printf '\n  %s redémarre en boucle :\n' "$s"
      compose_diagnosis "$s" && return 2
      reported=1
    fi
    sleep 3
  done
  [ $reported = 1 ] || { printf '\n  %s pas sain après %s s :\n' "$s" "$t"; compose_diagnosis "$s" || true; }
  return 1
}
# Données d'une version précédente (PostgreSQL 16, Redis 7.4) : à migrer avant de démarrer les nouvelles images, sinon
# PostgreSQL 18 créerait une base vide à côté et Valkey refuserait de démarrer.
scripts/upgrade-datastores.sh --check >&2 || die "données à migrer avant la mise à jour : sauvegarde (scripts/backup.sh), docker compose down, scripts/upgrade-datastores.sh, puis relancer ce script."
if [ "$WITH_MON" = 1 ]; then
  docker compose up -d postgres >/dev/null; wait_healthy postgres 120 || die "PostgreSQL ne devient pas sain (cause et remède ci-dessus)."
  docker compose --profile setup run --rm observability-setup >/dev/null \
    && ok "supervision : comptes de lecture Elasticsearch / PostgreSQL" || die "observability-setup a échoué (docker compose --profile setup run --rm observability-setup)."
fi
# --remove-orphans : retire les conteneurs de services qui ne font plus partie de la pile (ex. Kibana et Filebeat,
# remplacés par Loki et Alloy) ; leurs volumes et données sont conservés.
docker compose up -d --quiet-pull --remove-orphans || die "démarrage incomplet (docker compose ps ; docker compose logs)." 
wait_healthy api 300 || die "l'api ne devient pas saine (cause et remède ci-dessus ; docker compose logs api)."
ok "api saine"
for s in storage-mounter ffmpeg-launcher; do wait_healthy "$s" 180 && ok "$s sain" || warn "$s pas encore sain (docker compose logs $s)."; done
gf_api() {  # gf_api UTILISATEUR MOT_DE_PASSE MÉTHODE CHEMIN [JSON] : appel de l'API de Grafana DANS son conteneur ;
  # identifiants et corps passés par l'entrée standard (configuration curl), jamais en argument.
  local esc_u esc_p cfg
  esc_u=${1//\\/\\\\}; esc_u=${esc_u//\"/\\\"}; esc_p=${2//\\/\\\\}; esc_p=${esc_p//\"/\\\"}
  cfg="user = \"$esc_u:$esc_p\""
  if [ -n "${5:-}" ]; then local d=${5//\\/\\\\}; d=${d//\"/\\\"}; cfg+=$'\n'"data = \"$d\""$'\n'"header = \"Content-Type: application/json\""; fi
  printf '%s\n' "$cfg" | docker compose exec -T grafana curl -s -K - -X "$3" -w '\n%{http_code}' "http://localhost:3000$4" 2>/dev/null
}
json_str() { local v=${1//\\/\\\\}; v=${v//\"/\\\"}; printf '"%s"' "$v"; }
if [ "$GF_APPLY" = 1 ]; then
  wait_healthy grafana 180 || die "Grafana ne devient pas sain : identifiants non modifiés (docker compose logs grafana)."
  NEW_PASS=$(cat "$GF_SECRET"); NEW_USER=$(env_get GRAFANA_ADMIN_USER)
  gf_restore() { gf_write_secret "$GF_OLD_PASS"; env_set GRAFANA_ADMIN_USER "$GF_OLD_USER"; docker compose up -d grafana >/dev/null 2>&1 || true; }
  ME=$(gf_api "$GF_OLD_USER" "$GF_OLD_PASS" GET /api/user)
  if [ "${ME##*$'\n'}" != 200 ]; then
    gf_restore; die "anciens identifiants Grafana refusés (HTTP ${ME##*$'\n'}) : rien n'a été modifié. Mot de passe oublié : voir docs/installation.md, « Grafana »."
  fi
  UID_GF=$(printf '%s' "$ME" | grep -o '"id":[0-9]*' | head -n1 | cut -d: -f2)
  EMAIL=$(printf '%s' "$ME" | grep -o '"email":"[^"]*"' | head -n1 | cut -d'"' -f4)
  R=$(gf_api "$GF_OLD_USER" "$GF_OLD_PASS" PUT "/api/admin/users/$UID_GF/password" "{\"password\":$(json_str "$NEW_PASS")}")
  [ "${R##*$'\n'}" = 200 ] || { gf_restore; die "mot de passe Grafana non modifié (HTTP ${R##*$'\n'}) : anciens identifiants conservés."; }
  if [ "$NEW_USER" != "$GF_OLD_USER" ]; then
    R=$(gf_api "$GF_OLD_USER" "$NEW_PASS" PUT "/api/users/$UID_GF" "{\"login\":$(json_str "$NEW_USER"),\"name\":$(json_str "$NEW_USER"),\"email\":$(json_str "${EMAIL:-$NEW_USER@localhost}")}")
    [ "${R##*$'\n'}" = 200 ] || warn "nom de l'administrateur Grafana non modifié (HTTP ${R##*$'\n'}) : connexion avec « $GF_OLD_USER » et le nouveau mot de passe."
  fi
  R=$(gf_api "$NEW_USER" "$NEW_PASS" GET /api/user)
  if [ "${R##*$'\n'}" = 200 ]; then ok "identifiants Grafana modifiés et vérifiés (connexion de « $NEW_USER »)"
  else warn "connexion de « $NEW_USER » refusée après modification (HTTP ${R##*$'\n'}) : voir docs/installation.md, « Grafana »."; fi
  NEW_PASS= GF_OLD_PASS=
fi
# Transcodage GPU : même vérification que les jobs (le lanceur crée un conteneur de job muni du GPU et encode en
# h264_nvenc). Le jeton du lanceur est lu dans le conteneur, jamais passé en argument ni affiché.
NVENC_RESULT=
if [ "$GPU_MODE" != off ]; then
  NVENC_RESULT=$(docker compose exec -T ffmpeg-launcher python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8090/nvenc?refresh=true",
                             headers={"Authorization": "Bearer " + os.environ["LAUNCHER_TOKEN"]})
s = json.load(urllib.request.urlopen(req, timeout=120))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))' 2>/dev/null || echo "NON vérification impossible (docker compose logs ffmpeg-launcher)")
  case "$NVENC_RESULT" in
    OUI*) ok "transcodage GPU vérifié : encodage d'essai h264_nvenc réussi dans un conteneur de job — jobs proxy en « NVENC (NVIDIA) »" ;;
    *) if [ "$GPU_STATE" = ready ]; then warn "GPU configuré mais NVENC inutilisable dans les conteneurs de job : ${NVENC_RESULT#NON } — transcodage CPU."
       else ok "transcodage CPU (« mode actuel (sans NVIDIA) ») : ${NVENC_RESULT#NON }"; fi ;;
  esac
fi
# Contrôle PAD « Send to » : analyse EBU R 103 d'essai sur GPU (OpenCL) dans un conteneur de job, résultat vérifié.
OPENCL_RESULT=
if [ "$GPU_MODE" != off ]; then
  OPENCL_RESULT=$(docker compose exec -T ffmpeg-launcher python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8090/opencl?refresh=true",
                             headers={"Authorization": "Bearer " + os.environ["LAUNCHER_TOKEN"]})
s = json.load(urllib.request.urlopen(req, timeout=120))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))' 2>/dev/null || echo "NON vérification impossible (docker compose logs ffmpeg-launcher)")
  case "$OPENCL_RESULT" in
    OUI*) ok "contrôle PAD sur GPU vérifié : analyse EBU R 103 d'essai OpenCL réussie dans un conteneur de job (résultat contrôlé)" ;;
    *) if [ "$GPU_STATE" = ready ]; then warn "GPU configuré mais OpenCL inutilisable dans les conteneurs de job : ${OPENCL_RESULT#NON } — contrôle PAD sur CPU."
       else ok "contrôle PAD (EBU R 103) sur CPU : ${OPENCL_RESULT#NON }"; fi ;;
  esac
fi
# Transcription Whisper : GPU NVIDIA obligatoire, vérifié par une transcription d'essai (CUDA) dans un conteneur de job.
CUDA_RESULT=
if [ "$GPU_MODE" != off ]; then
  CUDA_RESULT=$(docker compose exec -T ffmpeg-launcher python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8090/cuda?refresh=true",
                             headers={"Authorization": "Bearer " + os.environ["LAUNCHER_TOKEN"]})
s = json.load(urllib.request.urlopen(req, timeout=240))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))' 2>/dev/null || echo "NON vérification impossible (docker compose logs ffmpeg-launcher)")
  case "$CUDA_RESULT" in
    OUI*) ok "transcription Whisper sur GPU vérifiée : transcription d'essai CUDA réussie dans un conteneur de job" ;;
    *) warn "transcription Whisper indisponible, GPU NVIDIA obligatoire : ${CUDA_RESULT#NON }" ;;
  esac
fi
if [ "$WITH_LOGS" = 1 ]; then
  wait_healthy loki 180 && ok "Loki sain (rétention $(env_get LOGS_RETENTION_DAYS) j)" || warn "Loki pas encore sain (docker compose logs loki)."
  # Logs reçus : services connus de Loki ; avec la supervision, la même requête passe par Grafana (source mam-loki),
  # le mot de passe admin restant dans le conteneur Grafana.
  LOGS_SEEN=
  for _ in $(seq 1 20); do
    if [ "$WITH_MON" = 1 ]; then
      LOGS_SEEN=$(gf_api "$(env_get GRAFANA_ADMIN_USER)" "$(cat "$GF_SECRET" 2>/dev/null)" GET "/api/datasources/proxy/uid/mam-loki/loki/api/v1/label/service/values" | head -n1)
    else
      LOGS_SEEN=$(docker compose exec -T loki wget -q -O - "http://localhost:3100/loki/api/v1/label/service/values" 2>/dev/null || true)
    fi
    [[ "$LOGS_SEEN" == *'"api"'* ]] && break
    sleep 3
  done
  if [[ "$LOGS_SEEN" == *'"api"'* ]]; then
    ok "logs reçus$([ "$WITH_MON" = 1 ] && echo " dans Grafana (Loki)") : $(printf '%s' "$LOGS_SEEN" | grep -o '"data":\[[^]]*\]' | sed 's/"data":\[//; s/\]//; s/"//g; s/,/, /g')"
  else
    warn "aucun log de l'api visible dans Loki pour l'instant (docker compose logs alloy loki)."
  fi
fi
