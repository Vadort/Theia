#!/usr/bin/env bash
# Source MXL de test : écrit une vidéo (mire SMPTE ou balle animée) et un audio stéréo (sinus) dans un domaine MXL de
# ce serveur, à l'heure courante, avec l'écrivain GStreamer mxlsink de l'image d'ingest MXL déjà construite
# (mam-ingest-mxl) : aucune image ni aucun service supplémentaire. Pour TESTER l'ingest MXL et la page MXL.
#
#   scripts/mxl-test-source.sh start [options]   démarre (un seul générateur à la fois)
#   scripts/mxl-test-source.sh status            état et identifiants des flux
#   scripts/mxl-test-source.sh stop              arrête et retire le conteneur (les flux deviennent inactifs)
#
# Options de start :
#   --domain SOUS-DOSSIER   domaine sous la racine MXL (créé avec un domain_def.json) ; défaut : la racine
#   --size LxH              défaut 1920x1080      --fps N   défaut 25
#   --pattern smpte|ball    défaut smpte          --duration SECONDES   défaut 3600 (0 : jusqu'à stop)
#   --name NOM              libellé des flux, défaut « Test » (identifiants stables : même nom = mêmes flux)
#
# « Actif » qualifie un flux (l'écrivain l'alimente). Les flux de tout domaine sont visibles, mesurés, regardables en
# direct et enregistrables depuis la page MXL (sélecteur « Domaine », puis « Démarrer l'enregistrement »). Après --duration, les flux passent « arrêtés ».
#
# La racine est MXL_DOMAIN (.env) ou --root CHEMIN. Le conteneur écrit en root (la racine appartient à root).
# Swarm (pas de .env sur le worker) : lancé sur le nœud de l'ingest, le script reprend l'image et la racine MXL du
# conteneur mam_ingest en cours (ex. mam-media-mxl:<tag>, /dev/shm/mxl) ; à défaut, image Compose mam-ingest-mxl,
# puis la plus récente mam-media-mxl du nœud. MAM_MXL_IMAGE et --root l'emportent toujours.
# Il n'est jamais lancé par l'installation ; il écrit dans le domaine réel : ne pas l'utiliser en exploitation.
set -euo pipefail
cd "$(dirname "$0")/.."
NAME_C=mam-mxl-test-source
IMAGE=${MAM_MXL_IMAGE:-}
die() { printf 'erreur : %s\n' "$*" >&2; exit 1; }
env_get() { [ -f .env ] && grep -E "^$1=" .env | tail -n1 | cut -d= -f2- || true; }
uuid_of() {   # identifiant stable (forme UUID v5) à partir d'un texte
  local h; h=$(printf '%s' "$1" | sha1sum | cut -c1-32)
  printf '%s-%s-5%s-%x%s-%s\n' "${h:0:8}" "${h:8:4}" "${h:13:3}" $(( (0x${h:16:1} & 0x3) | 0x8 )) "${h:17:3}" "${h:20:12}"
}

CMD=${1:-}; shift || true
ROOT=$(env_get MXL_DOMAIN); SUB=""; SIZE=1920x1080; FPS=25; PATTERN=smpte; DURATION=3600; NAME=Test
while [ $# -gt 0 ]; do
  case "$1" in
    --root) ROOT=${2:?}; shift ;;
    --domain) SUB=${2:?}; shift ;;
    --size) SIZE=${2:?}; shift ;;
    --fps) FPS=${2:?}; shift ;;
    --pattern) PATTERN=${2:?}; shift ;;
    --duration) DURATION=${2:?}; shift ;;
    --name) NAME=${2:?}; shift ;;
    *) die "option inconnue : $1 (voir l'en-tête du script)" ;;
  esac
  shift
done

case "$CMD" in
  stop)
    if docker inspect "$NAME_C" >/dev/null 2>&1; then
      docker stop -t 5 "$NAME_C" >/dev/null 2>&1 || true
      docker rm -f "$NAME_C" >/dev/null 2>&1 || true
      echo "source MXL de test arrêtée (flux inactifs ; ils restent visibles dans le domaine jusqu'à leur nettoyage)"
    else echo "aucune source MXL de test en cours"; fi
    exit 0 ;;
  status)
    if [ "$(docker inspect -f '{{.State.Running}}' "$NAME_C" 2>/dev/null)" = true ]; then
      docker inspect -f 'en cours depuis {{.State.StartedAt}} ; fin prévue : {{index .Config.Labels "mam.mxl.end"}}' "$NAME_C"
      docker inspect -f '{{index .Config.Labels "mam.mxl.info"}}' "$NAME_C"
      sub=$(docker inspect -f '{{index .Config.Labels "mam.mxl.domain"}}' "$NAME_C")
      echo "page MXL : domaine « ${sub:-racine} » (sélecteur « Domaine »), flux enregistrables depuis ce domaine"
    else echo "aucune source MXL de test en cours"; fi
    exit 0 ;;
  start) ;;
  *) sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

# Swarm : image et racine de l'ingest MXL de ce nœud (service mam_ingest), sans .env ni option à retenir.
INGEST_C=$(docker ps -q --filter label=com.docker.swarm.service.name=mam_ingest 2>/dev/null | head -n1 || true)
if [ -n "$INGEST_C" ]; then
  [ -n "$IMAGE" ] || IMAGE=$(docker inspect -f '{{.Config.Image}}' "$INGEST_C" 2>/dev/null | sed 's/@sha256:.*//' || true)
  [ -n "$ROOT" ] || ROOT=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/mxl"}}{{.Source}}{{end}}{{end}}' \
    "$INGEST_C" 2>/dev/null || true)
fi
if [ -z "$IMAGE" ]; then
  if docker image inspect mam-ingest-mxl >/dev/null 2>&1; then IMAGE=mam-ingest-mxl     # Compose
  else IMAGE=$(docker image ls mam-media-mxl --format '{{.Repository}}:{{.Tag}}' 2>/dev/null \
         | grep -v ':<none>$' | grep -v ':latest$' | head -n1 || true)              # Swarm, ingest absent : plus récente
  fi
  IMAGE=${IMAGE:-mam-ingest-mxl}
fi

[ -n "$ROOT" ] || die "racine MXL inconnue : MXL_DOMAIN absent de .env (MXL activé ?) ; ou --root CHEMIN"
[[ "$ROOT" =~ ^/[A-Za-z0-9._/-]{1,200}$ ]] || die "racine invalide : $ROOT"
[ -z "$SUB" ] || [[ "$SUB" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$ ]] \
  || die "--domain : 1 ou 2 niveaux, lettres sans accent, chiffres, . _ - (ex. test)"
[[ "$SIZE" =~ ^([0-9]{3,4})x([0-9]{3,4})$ ]] || die "--size : LxH attendu (ex. 1280x720)"
W=${BASH_REMATCH[1]}; H=${BASH_REMATCH[2]}
[ $((W % 2)) -eq 0 ] && [ "$W" -le 3840 ] && [ "$H" -le 2160 ] || die "--size : largeur paire, 3840x2160 au plus"
[[ "$FPS" =~ ^[0-9]{1,2}$ ]] && [ "$FPS" -ge 1 ] && [ "$FPS" -le 60 ] || die "--fps : 1 à 60"
case "$PATTERN" in smpte|ball) ;; *) die "--pattern : smpte ou ball" ;; esac
[[ "$DURATION" =~ ^[0-9]{1,6}$ ]] || die "--duration : secondes (0 : sans limite)"
[[ "$NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$ ]] || die "--name : lettres sans accent, chiffres, _ - (32 au plus)"
docker image inspect "$IMAGE" >/dev/null 2>&1 \
  || die "image $IMAGE absente : activer MXL (scripts/install.sh), ou MAM_MXL_IMAGE=mam-media-mxl:<tag> en Swarm"
[ "$(docker inspect -f '{{.State.Running}}' "$NAME_C" 2>/dev/null)" = true ] && die "une source de test tourne déjà : $0 stop"
docker rm -f "$NAME_C" >/dev/null 2>&1 || true

DOMAIN=/mxl${SUB:+/$SUB}
VID=$(uuid_of "theia-mxl-test:$NAME:$SUB:video"); AID=$(uuid_of "theia-mxl-test:$NAME:$SUB:audio")
PREP=""
if [ -n "$SUB" ]; then   # domaine sous la racine, avec sa définition (lue par Theia et les applications MXL)
  PREP="mkdir -p $DOMAIN && chmod 755 $DOMAIN && [ -f $DOMAIN/domain_def.json ] || printf '{\"id\":\"$(uuid_of "theia-mxl-test-domain:$SUB")\",\"label\":\"$SUB\",\"description\":\"domaine de test (scripts/mxl-test-source.sh)\"}' > $DOMAIN/domain_def.json; "
fi
SRC="videotestsrc is-live=true pattern=$PATTERN"
GST="gst-launch-1.0 -e $SRC ! video/x-raw,format=v210,width=$W,height=$H,framerate=$FPS/1 ! mxlsink flow-id=$VID domain=$DOMAIN label=$NAME-video audiotestsrc is-live=true freq=1000 volume=0.1 ! audio/x-raw,format=F32LE,layout=interleaved,rate=48000,channels=2 ! mxlsink flow-id=$AID domain=$DOMAIN label=$NAME-audio"
RUN=$([ "$DURATION" -gt 0 ] && echo "exec timeout -s INT $DURATION $GST" || echo "exec $GST")
INFO="domaine ${SUB:-racine} ; vidéo $VID ($NAME-video, ${W}x${H} ${FPS} i/s) ; audio $AID ($NAME-audio)"
END=$([ "$DURATION" -gt 0 ] && date -d "+$DURATION seconds" '+%F %T' 2>/dev/null || echo "à l'arrêt (stop)")
docker run -d --name "$NAME_C" --user 0 --restart no --cpus "${MXL_TEST_CPUS:-1}" --memory "${MXL_TEST_MEMORY:-512m}" \
  --label "mam.mxl.info=$INFO" --label "mam.mxl.domain=$SUB" --label "mam.mxl.end=$END" \
  -v "$ROOT:/mxl" --entrypoint sh "$IMAGE" -c "$PREP$RUN" >/dev/null
sleep 3
[ "$(docker inspect -f '{{.State.Running}}' "$NAME_C" 2>/dev/null)" = true ] \
  || { docker logs --tail 20 "$NAME_C" >&2 || true; docker rm -f "$NAME_C" >/dev/null 2>&1; die "le générateur s'est arrêté (journal ci-dessus)"; }
echo "source MXL de test démarrée : $INFO (image $IMAGE, racine $ROOT)"
echo "durée : $([ "$DURATION" -gt 0 ] && echo "${DURATION} s (fin prévue : $END ; les flux deviennent alors « arrêtés »)" || echo "jusqu'à « $0 stop »")"
echo "page MXL : sélecteur « Domaine » → « ${SUB:-racine} », puis choisir le flux vidéo et « Démarrer l'enregistrement »"
echo "arrêt : $0 stop"
