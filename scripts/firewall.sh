#!/usr/bin/env bash
# Ouverture du pare-feu (ufw) d'un nœud du Swarm Theia. Procédure : docs/deployment.md, « Pare-feu avec ufw ».
#
#   scripts/firewall.sh                    demande l'IP du manager et des workers, puis le sous-réseau des utilisateurs
#   scripts/firewall.sh --manager IP --worker IP [--worker IP…] [--lan CIDR] [--newsroom IP]
#                       [--node IP] [--https] [--dry-run] [--yes]
#
# À lancer sur CHAQUE nœud. Le rôle du nœud (manager, premier worker, worker) est déduit de ses adresses IP
# (ou de --node). Les ports du Swarm (2377/tcp, 7946/tcp+udp, 4789/udp) ne sont ouverts qu'aux autres nœuds ;
# SSH (22/tcp) sur les workers depuis le manager seulement ; interface (MAM_HTTP_PORT, 8000) et Grafana
# (GRAFANA_PORT, 3000) depuis le sous-réseau des utilisateurs ; SRT (9000-9003/udp) et RTMP (1935-1938/tcp) sur le premier worker.
# --newsroom IP (répétable) : MOS (10540-10541/tcp, conduites) sur le premier worker, ouvert à ce seul logiciel de rédaction.
# Sans adresse, MOS reste fermé.
# --https (production, Traefik ; automatique si scripts/install.sh --https a été choisi) : 80/tcp et 443/tcp sur le
# manager seulement, à la place de l'interface et de Grafana (plus 3000 et 8443/tcp si accès par IP : MAM_HOST_IPS).
# N'active jamais ufw et ne retire aucune règle. Retour arrière : sudo ufw status numbered ; sudo ufw delete N.
set -euo pipefail

MANAGER="" LAN="" NODE="" DRY=0 YES=0 HTTPS=0
# Production choisie à l'installation (réglages du cluster) : HTTPS par Traefik.
grep -qs '^MAM_INSTALL_DEPLOY=prod$' "${MAM_CLUSTER_SETTINGS:-$(dirname "$0")/../deploy/swarm/local.override.env}" && HTTPS=1
# Accès par adresse IP en production (MAM_HOST_IPS) : Grafana sur https://IP:3000 par Traefik.
HTTPS_IP=0
grep -qsE '^MAM_HOST_IPS=.+' "${MAM_PRODUCTION_ENV:-$(dirname "$0")/../deploy/swarm/production.env}" && HTTPS_IP=1
WORKERS=() NEWSROOM=() ASKED=0
HTTP_PORT=${MAM_HTTP_PORT:-8000}
GRAFANA_PORT=${GRAFANA_PORT:-3000}

die() { echo "Erreur : $*" >&2; exit 1; }
valid_ip() {
  [[ $1 =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
  local o; for o in "${BASH_REMATCH[@]:1}"; do (( 10#$o <= 255 )) || return 1; done
}
valid_cidr() {
  [[ $1 =~ ^([0-9.]+)/([0-9]{1,2})$ ]] || return 1
  local addr=${BASH_REMATCH[1]} bits=${BASH_REMATCH[2]}   # valid_ip réécrit BASH_REMATCH
  valid_ip "$addr" && (( 10#$bits <= 32 ))
}
valid_port() { [[ $1 =~ ^[0-9]{1,5}$ ]] && (( $1 >= 1 && $1 <= 65535 )); }

while [ $# -gt 0 ]; do
  case $1 in
    --manager) MANAGER=${2:-}; shift 2 ;;
    --worker) WORKERS+=("${2:-}"); shift 2 ;;
    --lan) LAN=${2:-}; shift 2 ;;
    --newsroom) NEWSROOM+=("${2:-}"); shift 2 ;;
    --node) NODE=${2:-}; shift 2 ;;
    --https) HTTPS=1; shift ;;
    --no-https) HTTPS=0; shift ;;
    --dry-run) DRY=1; shift ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "option inconnue : $1 (voir --help)" ;;
  esac
done

valid_port "$HTTP_PORT" || die "MAM_HTTP_PORT invalide : $HTTP_PORT"
valid_port "$GRAFANA_PORT" || die "GRAFANA_PORT invalide : $GRAFANA_PORT"

ask() {  # ask VARIABLE "question" [défaut]
  local reply; ASKED=1
  read -r -p "$2${3:+ [$3]} : " reply || die "$2 : aucune réponse (entrée fermée) ; utiliser les options, voir --help"
  printf -v "$1" '%s' "${reply:-${3:-}}"
}

# --- Saisie ---------------------------------------------------------------------------------------------------------
while ! valid_ip "$MANAGER"; do
  [ -n "$MANAGER" ] && echo "Adresse IP invalide : $MANAGER" >&2
  ask MANAGER "Adresse IP du manager"
done
if [ ${#WORKERS[@]} -eq 0 ]; then
  echo "Adresses IP des workers, une par ligne (le premier reçoit les directs SRT et RTMP) ; ligne vide pour terminer."
  while :; do
    ask w "Worker $(( ${#WORKERS[@]} + 1 ))"
    [ -z "$w" ] && { [ ${#WORKERS[@]} -gt 0 ] && break; echo "Au moins un worker est requis." >&2; continue; }
    valid_ip "$w" || { echo "Adresse IP invalide : $w" >&2; continue; }
    WORKERS+=("$w")
  done
fi
for w in "${WORKERS[@]}"; do
  valid_ip "$w" || die "adresse IP de worker invalide : $w"
  [ "$w" != "$MANAGER" ] || die "$w est à la fois manager et worker"
done
[ "$(printf '%s\n' "${WORKERS[@]}" | sort | uniq -d)" = "" ] || die "worker indiqué deux fois"
[ ${#WORKERS[@]} -le 4 ] || die "4 workers au plus (docs/deployment.md)"

if [ -z "$LAN" ]; then ask LAN "Sous-réseau autorisé pour l'interface, Grafana, SRT et RTMP" "${MANAGER%.*}.0/24"; fi
valid_cidr "$LAN" || die "sous-réseau invalide : $LAN (ex. 192.168.1.0/24)"

# --- Rôle de ce nœud --------------------------------------------------------------------------------------------------
ALL=("$MANAGER" "${WORKERS[@]}")
if [ -z "$NODE" ]; then
  LOCAL_IPS=$(ip -4 -o addr show 2>/dev/null | awk '{split($4, a, "/"); print a[1]}')
  for ip in "${ALL[@]}"; do grep -qxF "$ip" <<<"$LOCAL_IPS" && { NODE=$ip; break; }; done
  [ -n "$NODE" ] || die "aucune des adresses indiquées n'appartient à cette machine ; préciser --node IP"
fi
valid_ip "$NODE" || die "--node invalide : $NODE"
printf '%s\n' "${ALL[@]}" | grep -qxF "$NODE" || die "--node $NODE n'est ni le manager ni un worker"
if [ "$NODE" = "$MANAGER" ]; then ROLE="manager"
elif [ "$NODE" = "${WORKERS[0]}" ]; then ROLE="premier worker (FFmpeg + ingest SRT et RTMP)"
else ROLE="worker (FFmpeg)"; fi

# Rédaction (MOS, sans chiffrement) : seulement ses adresses. Demandée si le script pose déjà des questions, sur le nœud concerné.
if [ "$NODE" = "${WORKERS[0]}" ] && [ ${#NEWSROOM[@]} -eq 0 ] && [ $ASKED -eq 1 ]; then
  echo "Logiciel de rédaction (conduites MOS) : son adresse IP, une par ligne ; ligne vide s'il n'y en a pas, ou pour terminer."
  while :; do
    ask n "Serveur de rédaction $(( ${#NEWSROOM[@]} + 1 ))"
    [ -n "$n" ] || break
    valid_ip "$n" || { echo "Adresse IP invalide : $n" >&2; continue; }
    NEWSROOM+=("$n")
  done
fi
for n in "${NEWSROOM[@]}"; do valid_ip "$n" || die "adresse du serveur de rédaction invalide : $n"; done

# --- Règles -----------------------------------------------------------------------------------------------------------
RULES=()  # "source port proto commentaire"
for peer in "${ALL[@]}"; do
  [ "$peer" = "$NODE" ] && continue
  RULES+=("$peer 2377 tcp swarm-gestion" "$peer 7946 tcp swarm-decouverte" "$peer 7946 udp swarm-decouverte"
          "$peer 4789 udp swarm-overlay")
done
[ "$NODE" != "$MANAGER" ] && RULES+=("$MANAGER 22 tcp ssh-depuis-manager")
if [ $HTTPS -eq 1 ]; then
  [ "$NODE" != "$MANAGER" ] || RULES+=("$LAN 80 tcp traefik-http" "$LAN 443 tcp traefik-https")
  [ "$NODE" != "$MANAGER" ] || [ $HTTPS_IP -eq 0 ] || RULES+=("$LAN 3000 tcp traefik-grafana-ip" "$LAN 8443 tcp traefik-dashboard-ip")
else
  RULES+=("$LAN $HTTP_PORT tcp mam-interface" "$LAN $GRAFANA_PORT tcp grafana")
fi
if [ "$NODE" = "${WORKERS[0]}" ]; then
  RULES+=("$LAN 9000:9003 udp srt-ingest" "$LAN 1935:1938 tcp rtmp-ingest")
  for n in "${NEWSROOM[@]}"; do RULES+=("$n 10540:10541 tcp mos-redaction"); done
fi

echo
echo "Nœud : $NODE — $ROLE"
echo "Manager : $MANAGER ; workers : ${WORKERS[*]} ; utilisateurs : $LAN"
echo "Règles ufw ajoutées (aucune n'est retirée, ufw n'est pas activé) :"
for r in "${RULES[@]}"; do
  read -r src port proto comment <<<"$r"
  printf '  %-18s → port %-9s %s  (%s)\n' "$src" "$port" "$proto" "$comment"
done
[ "$NODE" != "${WORKERS[0]}" ] || [ ${#NEWSROOM[@]} -gt 0 ] || echo "Conduites MOS : aucun serveur de rédaction indiqué, 10540 et 10541 non ouverts (--newsroom IP)."
[ "$NODE" != "${WORKERS[0]}" ] || [ ${#NEWSROOM[@]} -eq 0 ] || echo "Règle MOS plus large d'une version précédente : la retirer à la main (sudo ufw status numbered)."
echo "Retour arrière : sudo ufw status numbered, puis sudo ufw delete <NUMÉRO>."
echo

SUDO=(); [ "$(id -u)" -eq 0 ] || SUDO=(sudo)
if [ $DRY -eq 1 ]; then
  for r in "${RULES[@]}"; do
    read -r src port proto comment <<<"$r"
    echo "${SUDO[*]:+${SUDO[*]} }ufw allow from $src to any port $port proto $proto comment theia-$comment"
  done
  exit 0
fi

command -v ufw >/dev/null || die "ufw introuvable : installer ufw ou ouvrir ces ports avec le pare-feu du système"
if [ $YES -eq 0 ]; then
  ask ok "Appliquer ces règles ? (oui/non)" "non"
  [[ $ok =~ ^(o|oui|y|yes)$ ]] || { echo "Aucune modification."; exit 0; }
fi
for r in "${RULES[@]}"; do
  read -r src port proto comment <<<"$r"
  "${SUDO[@]}" ufw allow from "$src" to any port "$port" proto "$proto" comment "theia-$comment"
done
STATUS=$("${SUDO[@]}" ufw status | head -1)
echo
echo "$STATUS"
[[ $STATUS == *inactive* ]] && echo "ufw est inactif : règles enregistrées mais sans effet tant qu'ufw n'est pas activé." \
  "Avant « sudo ufw enable », vérifier que SSH est autorisé pour ne pas perdre l'accès à distance."
echo "Vérification : sudo ufw status numbered"
