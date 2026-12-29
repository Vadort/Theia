# shellcheck shell=bash
# scripts/install.sh — GPU NVIDIA : détection, toolkit, workers Swarm.
# Chargé par scripts/install.sh, jamais lancé seul.

# =========================================================================================================
step "GPU NVIDIA (NVENC et décodage NVDEC des proxys et des briques, contrôle PAD OpenCL, transcription Whisper)"
# Résultat : GPU_STATE = off | none | nodriver | ready | unconfigured. « ready » = pilote fonctionnel et toolkit
# configuré dans Docker ; l'encodage réel est vérifié après le démarrage (conteneur de job + h264_nvenc).
GPU_STATE=none
PCI=${MAM_INSTALL_SYSFS_PCI:-/sys/bus/pci/devices}       # variables réservées aux tests du script
OS_RELEASE=${MAM_INSTALL_OS_RELEASE:-/etc/os-release}
NVSMI=${MAM_INSTALL_NVIDIA_SMI:-nvidia-smi}; NVCTK=${MAM_INSTALL_NVIDIA_CTK:-nvidia-ctk}
pci_nvidia() { local d; for d in "$PCI"/*; do
  [ "$(cat "$d/vendor" 2>/dev/null)" = 0x10de ] && [[ "$(cat "$d/class" 2>/dev/null)" == 0x03* ]] && return 0; done; return 1; }
runtime_ready() { command -v "$NVCTK" >/dev/null && docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -q '"nvidia"'; }
os_family() { local id like; id=$( . "$OS_RELEASE" 2>/dev/null; echo "${ID:-}" ); like=$( . "$OS_RELEASE" 2>/dev/null; echo "${ID_LIKE:-}" )
  case " $id $like " in
    *" debian "*|*" ubuntu "*) echo apt ;;
    *" rhel "*|*" fedora "*|*" centos "*|*" rocky "*|*" almalinux "*|*" amzn "*) command -v dnf >/dev/null && echo dnf || echo yum ;;
    *" suse "*|*" opensuse "*|*" sles "*|*" opensuse-leap "*|*" opensuse-tumbleweed "*) echo zypper ;;
    *" arch "*) echo pacman ;;
    *) echo unsupported ;;
  esac; }
NV_REPO=https://nvidia.github.io/libnvidia-container
install_toolkit() {  # install_toolkit FAMILLE — dépôt officiel NVIDIA (Arch : paquet de la distribution)
  local fam=$1 key=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  case "$fam" in
    apt)
      curl -fsSL "$NV_REPO/gpgkey" | $SUDO gpg --batch --yes --dearmor -o "$key" &&
      curl -fsSL "$NV_REPO/stable/deb/nvidia-container-toolkit.list" \
        | sed "s#deb https://#deb [signed-by=$key] https://#g" \
        | $SUDO tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null &&
      $SUDO apt-get update -qq && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nvidia-container-toolkit ;;
    dnf|yum)
      curl -fsSL "$NV_REPO/stable/rpm/nvidia-container-toolkit.repo" | $SUDO tee /etc/yum.repos.d/nvidia-container-toolkit.repo >/dev/null &&
      $SUDO "$fam" install -y -q nvidia-container-toolkit ;;
    zypper)
      { zypper lr 2>/dev/null | grep -q nvidia-container-toolkit || $SUDO zypper -q ar "$NV_REPO/stable/rpm/nvidia-container-toolkit.repo"; } &&
      $SUDO zypper -q --gpg-auto-import-keys install -y nvidia-container-toolkit ;;
    pacman) $SUDO pacman -S --needed --noconfirm nvidia-container-toolkit ;;
    *) return 1 ;;
  esac
}
# --- GPU des workers Swarm : les conteneurs FFmpeg tournent sur les nœuds media (lanceur FFmpeg de chaque nœud,
# Docker local) ; c'est sur eux que le toolkit est nécessaire, pas sur le manager. Même démarche que pour ce serveur.
WORKER_GPU_READY=()
worker_gpu_script() {  # script exécuté sur le worker (bash, root par sudo) : toolkit, runtime NVIDIA, redémarrage Docker
  declare -f os_family install_toolkit
  printf 'NV_REPO=%q; OS_RELEASE=/etc/os-release\n' "$NV_REPO"
  cat <<'EOS'
if [ "$(id -u)" = 0 ]; then SUDO=; else SUDO=sudo; fi
FAM=$(os_family); [ "$FAM" != unsupported ] || { echo "distribution non prise en charge pour l'installation automatique"; exit 3; }
command -v nvidia-ctk >/dev/null || install_toolkit "$FAM" || exit 4
command -v nvidia-ctk >/dev/null || exit 4
$SUDO nvidia-ctk runtime configure --runtime=docker >/dev/null && $SUDO systemctl restart docker || exit 5
for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker info --format '{{json .Runtimes}}' | grep -q '"nvidia"'
EOS
}
worker_gpu() {  # worker_gpu USER@HÔTE : détection, puis installation du toolkit (accord demandé) sur le worker
  local w=$1 nv b rc tty=()
  if ! nv=$(wsh_to "$w" 'command -v nvidia-smi >/dev/null && timeout 20 nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -n1' 2>/dev/null) || [ -z "$nv" ]; then
    if wsh_to "$w" 'for d in /sys/bus/pci/devices/*; do [ "$(cat $d/vendor 2>/dev/null)" = 0x10de ] && case "$(cat $d/class 2>/dev/null)" in 0x03*) exit 0;; esac; done; exit 1' 2>/dev/null; then
      warn "$w : carte NVIDIA présente mais pilote absent ou en erreur (nvidia-smi) : transcodage CPU sur ce worker."
      MANUAL+=("GPU NVIDIA du worker $w : installer/réparer le pilote (nvidia-smi doit lister la carte), puis relancer scripts/install.sh --swarm (docs/deployment.md, « Carte NVIDIA »).")
    else ok "$w : aucun GPU NVIDIA : transcodage CPU (libx264)"; fi
    return 0
  fi
  ok "$w : GPU $(printf '%s' "$nv" | sed 's/, / — pilote /')"
  if wsh_to "$w" "command -v nvidia-ctk >/dev/null && docker info --format '{{json .Runtimes}}' | grep -q '\"nvidia\"'" 2>/dev/null; then
    ok "$w : NVIDIA Container Toolkit déjà configuré dans Docker (rien à faire)"; WORKER_GPU_READY+=("$w"); return 0
  fi
  local fix="sur $w : installer nvidia-container-toolkit, sudo nvidia-ctk runtime configure --runtime=docker, sudo systemctl restart docker, puis relancer scripts/install.sh --swarm (commandes complètes : docs/deployment.md, « Carte NVIDIA »)"
  # sudo sur le worker : sans mot de passe (sudo -n) ou saisi dans une session SSH interactive (-t, terminal requis).
  if ! wsh_to "$w" '[ "$(id -u)" = 0 ] || sudo -n true' >/dev/null 2>&1; then
    [ -t 0 ] && [ -t 1 ] || { warn "$w : toolkit absent, sudo du worker demande un mot de passe (terminal requis) : transcodage CPU."; MANUAL+=("GPU NVIDIA : $fix."); return 0; }
    tty=(-t)
  fi
  if ! confirm_soft "installer/configurer NVIDIA Container Toolkit sur le worker $w (sudo) puis y redémarrer Docker (lanceur FFmpeg, ingest et montage du worker redémarrent) ?"; then
    warn "$w : configuration GPU refusée ou non interactive sans --yes : transcodage CPU sur ce worker."; MANUAL+=("GPU NVIDIA : $fix."); return 0
  fi
  [ ${#tty[@]} = 0 ] || info "$w : mot de passe sudo du worker demandé ci-dessous"
  b=$(worker_gpu_script | base64 -w0)
  "${SSH_AS[@]}" "$SSH_BIN" "${tty[@]}" -o ConnectTimeout=10 "$w" "bash -c \"\$(echo $b | base64 -d)\""; rc=$?
  case $rc in
    0) ok "$w : runtime NVIDIA configuré dans Docker, Docker redémarré"; WORKER_GPU_READY+=("$w") ;;
    3) warn "$w : distribution non prise en charge pour l'installation automatique du toolkit : transcodage CPU."; MANUAL+=("GPU NVIDIA : $fix (documentation NVIDIA).") ;;
    *) warn "$w : installation/configuration du toolkit en échec (code $rc, voir ci-dessus) : transcodage CPU."; MANUAL+=("GPU NVIDIA : $fix.") ;;
  esac
}
swarm_gpu_check() {  # encodage NVENC / analyse OpenCL d'essai par le lanceur FFmpeg d'un worker (conteneur de job réel)
  local w=$1 what=$2 cid res py
  py='import json, os, sys, urllib.request
t = os.environ.get("LAUNCHER_TOKEN") or open(os.environ.get("LAUNCHER_TOKEN_FILE", "/run/secrets/launcher_token")).read().strip()
req = urllib.request.Request("http://127.0.0.1:8090/" + sys.argv[1] + "?refresh=true", headers={"Authorization": "Bearer " + t})
s = json.load(urllib.request.urlopen(req, timeout=120))
print(("OUI " if s.get("available") else "NON ") + str(s.get("reason") or ""))'
  cid=$(wsh_to "$w" "docker ps -q --filter label=com.docker.swarm.service.name=mam_ffmpeg-launcher --filter status=running | head -n1" 2>/dev/null)
  [ -n "$cid" ] || { echo "NON lanceur FFmpeg introuvable sur $w"; return; }
  res=$(wsh_to "$w" "docker exec $cid python -c '$(printf '%s' "$py" | sed "s/'/'\\\\''/g")' $what" 2>/dev/null) || res=""
  echo "${res:-NON vérification impossible (docker service logs mam_ffmpeg-launcher)}"
}
gpu_manual() {  # marche à suivre (affichée tout de suite et rappelée à la fin) quand le GPU n'est pas configuré
  info "$1 Prérequis : pilote fonctionnel (nvidia-smi), nvidia-container-toolkit, sudo nvidia-ctk runtime configure --runtime=docker, sudo systemctl restart docker, puis relancer ce script."
  MANUAL+=("GPU NVIDIA : $1 Prérequis : pilote NVIDIA fonctionnel (nvidia-smi), puis nvidia-container-toolkit, « sudo nvidia-ctk runtime configure --runtime=docker », « sudo systemctl restart docker », et relancer scripts/install.sh (https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).")
}

# Swarm avec workers : FFmpeg ne tourne pas sur ce serveur (manager : données et API) → GPU traité sur chaque worker.
SWARM_HAS_WORKERS=0
if [ -n "$WORKER_OPT" ] || { [ "$MODE_OPT" = swarm ] && grep -qE '^MAM_WORKERS=.+' deploy/swarm/local.override.env 2>/dev/null; }; then
  SWARM_HAS_WORKERS=1
fi
if [ "$GPU_MODE" = off ]; then
  GPU_STATE=off; ok "détection désactivée (--no-gpu) : transcodage CPU, FFMPEG_NVENC=off"
  warn "--no-gpu : la brique Transcription (Whisper) échouera, un GPU NVIDIA détecté est obligatoire."
elif [ "$SWARM_HAS_WORKERS" = 1 ]; then
  ok "Swarm avec worker(s) : FFmpeg tourne sur les workers, GPU et toolkit vérifiés sur chacun d'eux (étape « GPU des workers »)"
elif ! command -v "$NVSMI" >/dev/null; then
  if pci_nvidia; then
    GPU_STATE=nodriver
    warn "carte NVIDIA présente mais nvidia-smi absent (pilote non installé) : poursuite en mode CPU."
    gpu_manual "installer le pilote propriétaire de la distribution (non fait par le script)."
  else ok "aucun GPU NVIDIA détecté : transcodage CPU (libx264)"; fi
elif ! NV_OUT=$(timeout 20 "$NVSMI" --query-gpu=name,driver_version --format=csv,noheader 2>&1) || [ -z "$NV_OUT" ]; then
  GPU_STATE=nodriver
  warn "nvidia-smi en erreur (pilote indisponible ou non chargé : $(printf '%s' "$NV_OUT" | head -n1 | cut -c1-160)) : poursuite en mode CPU."
  gpu_manual "réparer le pilote (nvidia-smi doit lister la carte ; redémarrage souvent nécessaire après une mise à jour du noyau)."
else
  ok "GPU : $(printf '%s' "$NV_OUT" | head -n1 | sed 's/, / — pilote /')"
  if runtime_ready; then
    GPU_STATE=ready; ok "NVIDIA Container Toolkit déjà configuré dans Docker (rien à faire)"
  else
    GPU_STATE=unconfigured
    FAM=$(os_family)
    if [ "$(id -u)" -eq 0 ]; then SUDO=; elif command -v sudo >/dev/null; then SUDO=sudo; else SUDO=NONE; fi
    STACK_UP=$(docker compose ps -q 2>/dev/null | wc -l || echo 0)
    if [ "$FAM" = unsupported ]; then
      warn "distribution non prise en charge pour l'installation automatique du toolkit : configuration GPU inchangée, mode CPU."
      gpu_manual "installer le toolkit selon la documentation NVIDIA pour cette distribution."
    elif [ "$SUDO" = NONE ]; then
      warn "sudo absent (et script non lancé en root) : toolkit non installé, mode CPU."
      gpu_manual "relancer le script avec un compte sudo, ou installer à la main."
    elif [ "$CHECK_ONLY" = 1 ]; then
      info "toolkit absent ou non configuré : il sera installé ($FAM) lors de l'installation."
    elif ! confirm_soft "installer/configurer NVIDIA Container Toolkit ($FAM, sudo) puis redémarrer Docker$([ "$STACK_UP" -gt 0 ] && echo ' (les conteneurs de cette machine redémarrent)') ?"; then
      warn "configuration GPU refusée ou non interactive sans --yes : mode CPU."
      gpu_manual "relancer scripts/install.sh --yes, ou suivre la procédure manuelle."
    else
      if command -v "$NVCTK" >/dev/null; then ok "nvidia-container-toolkit déjà installé"
      elif install_toolkit "$FAM" && command -v "$NVCTK" >/dev/null; then ok "nvidia-container-toolkit installé ($FAM)"
      else FAILED_TK=1; fi
      if [ -n "${FAILED_TK:-}" ]; then
        warn "installation de nvidia-container-toolkit échouée : mode CPU (voir la sortie ci-dessus)."
        gpu_manual "installer le toolkit à la main."
      elif $SUDO "$NVCTK" runtime configure --runtime=docker >/dev/null && $SUDO systemctl restart docker; then
        for _ in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
        if runtime_ready; then GPU_STATE=ready; ok "runtime NVIDIA configuré dans Docker, Docker redémarré"
        else warn "runtime NVIDIA absent de « docker info » après configuration : mode CPU."; gpu_manual "vérifier /etc/docker/daemon.json."; fi
      else
        warn "nvidia-ctk runtime configure / redémarrage de Docker en échec : mode CPU."
        gpu_manual "configurer le runtime à la main."
      fi
    fi
  fi
fi
