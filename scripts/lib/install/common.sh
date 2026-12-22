# shellcheck shell=bash
# scripts/install.sh — affichage, confirmations, lecture et écriture de .env.
# Chargé par scripts/install.sh, jamais lancé seul.

# --- Affichage --------------------------------------------------------------------------------------------
STEP=0
step() { STEP=$((STEP + 1)); printf '\n\033[1m[%d] %s\033[0m\n' "$STEP" "$*"; }
ok()   { printf '  \033[32mOK\033[0m    %s\n' "$*"; }
info() { printf '  ..    %s\n' "$*"; }
warn() { printf '  \033[33mATTENTION\033[0m %s\n' "$*"; WARNINGS+=("$*"); }
die()  { printf '\n\033[31mERREUR\033[0m %s\n' "$*" >&2; exit 1; }
WARNINGS=()
MANUAL=()
# shellcheck source=lib/diagnose.sh
. scripts/lib/diagnose.sh   # cause probable et remède d'un service qui ne démarre pas (logs)

# Confirmation qui n'arrête pas l'installation : non interactif sans --yes → « non ».
confirm_soft() { [ "$YES" = 1 ] && return 0; [ -t 0 ] || return 1; local r; read -r -p "  ?     $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]; }

confirm() {  # confirm "question" → 0 si oui
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || die "$1 — relancer avec --yes pour une exécution non interactive"
  local r; read -r -p "  ?     $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]
}

# --- .env : lecture et écriture sans l'interpréter (valeurs avec espaces, ex. ES_JAVA_OPTS) ------------------
env_get() { [ -f "$ENV_FILE" ] || return 0; grep -m1 "^$1=" "$ENV_FILE" | cut -d= -f2- || true; }
env_has() { [ -f "$ENV_FILE" ] && grep -q "^$1=" "$ENV_FILE"; }
env_del() {  # retire KEY de .env (migration)
  local tmp; tmp=$(mktemp "$ROOT/.env.XXXXXX"); chmod 600 "$tmp"
  grep -v "^$1=" "$ENV_FILE" >"$tmp" || true; mv "$tmp" "$ENV_FILE"
}
env_set() {  # remplace ou ajoute KEY=VALUE (valeur validée en amont, sans retour à la ligne)
  local k=$1 v=$2 tmp
  tmp=$(mktemp "$ROOT/.env.XXXXXX"); chmod 600 "$tmp"
  if grep -q "^$k=" "$ENV_FILE"; then
    awk -v k="$k" -v v="$v" 'BEGIN{FS=OFS="="} $1==k && !d {print k "=" v; d=1; next} {print}' "$ENV_FILE" >"$tmp"
  else
    cat "$ENV_FILE" >"$tmp"; printf '%s=%s\n' "$k" "$v" >>"$tmp"
  fi
  mv "$tmp" "$ENV_FILE"
}
rand_secret() { openssl rand -hex 24; }

# Adresse IPv4 de ce serveur sur le réseau (vide si aucune route).
detect_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<NF;i++) if ($i=="src") print $(i+1)}' | head -n1; }
