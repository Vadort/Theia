# shellcheck shell=bash
# scripts/install.sh — comptes Grafana et Traefik.
# Chargé par scripts/install.sh, jamais lancé seul.

# Administrateur Grafana. Mot de passe : fichier secrets/grafana_admin_password (dossier 0700 non versionné, fichier
# 0644 lisible par l'uid 472 de Grafana dans le conteneur), lu par Grafana via GF_SECURITY_ADMIN_PASSWORD__FILE ;
# jamais dans .env, en argument de commande, dans la sortie du script ni dans l'environnement des conteneurs.
# Grafana n'applique ce compte qu'à sa PREMIÈRE initialisation : sur une installation existante, le changement
# passe par son API (anciens identifiants), après confirmation, et seulement avec --reset-grafana-credentials ou
# une réponse explicite.
GF_SECRET=secrets/grafana_admin_password
GF_APPLY=0 GF_OLD_USER= GF_OLD_PASS= GF_NEW_PASS=
gf_pass_ok() {  # 12 à 128 caractères, sans caractère de contrôle (retour à la ligne, tabulation…)
  [ ${#1} -ge 12 ] && [ ${#1} -le 128 ] && ! [[ "$1" =~ [[:cntrl:]] ]]
}
gf_write_secret() {  # gf_write_secret MOT_DE_PASSE : écriture atomique, droits restreints
  local tmp
  (umask 077; mkdir -p secrets); chmod 700 secrets
  tmp=$(mktemp secrets/.grafana.XXXXXX)
  printf '%s' "$1" >"$tmp"; chmod 644 "$tmp"; mv "$tmp" "$GF_SECRET"
}
cred_ask() {  # cred_ask QUI DÉFAUT NOM_OPTION FICHIER_OPTION OPTION_FICHIER : nom et mot de passe (CRED_USER, CRED_PASS) ;
  # QUI : « de l'administrateur Grafana », « de l'utilisateur du tableau de bord Traefik »… ; renvoie 1 sans saisie possible
  local who=$1 def=$2 u=$3 file=$4 opt=$5 p1 p2 i
  if [ -n "$file" ]; then
    IFS= read -r CRED_PASS <"$file" || true
    gf_pass_ok "$CRED_PASS" || die "$opt : mot de passe de 12 à 128 caractères attendu, sans caractère de contrôle."
    CRED_USER=${u:-$def}; return 0
  fi
  [ -t 0 ] || return 1
  if [ -z "$u" ]; then
    for i in 1 2 3; do
      read -r -p "  ?     Nom $who [$def] : " u; u=${u:-$def}
      gf_user_ok "$u" && break
      printf '        1 à 64 caractères : lettres, chiffres, . _ @ -\n'; u=
    done
    [ -n "$u" ] || die "nom $who invalide."
  fi
  CRED_USER=$u
  for i in 1 2 3; do
    read -r -s -p "  ?     Mot de passe de $u (12 caractères min., saisie masquée) : " p1; printf '\n'
    if ! gf_pass_ok "$p1"; then printf '        12 à 128 caractères, sans caractère de contrôle.\n'; continue; fi
    read -r -s -p "  ?     Confirmer le mot de passe : " p2; printf '\n'
    [ "$p1" = "$p2" ] && { CRED_PASS=$p1; p1= p2=; return 0; }
    printf '        Les deux saisies diffèrent.\n'
  done
  p1= p2=
  die "mot de passe $who non confirmé après 3 essais : rien n'a été modifié."
}
gf_ask() {  # demande nom et mot de passe (GF_NEW_USER, GF_NEW_PASS) ; renvoie 1 sans saisie possible
  cred_ask "de l'administrateur Grafana" "$1" "${GF_USER_OPT:-}" "$GF_PASS_FILE" --grafana-password-file || return 1
  GF_NEW_USER=$CRED_USER GF_NEW_PASS=$CRED_PASS CRED_PASS=
}
# Tableau de bord Traefik (production) : utilisateur mémorisé par swarm.sh (TRAEFIK_DASHBOARD_USER, prod.override.env),
# mot de passe dans secrets/traefik_dashboard_password (0600, lisible par l'administrateur seulement ; secret Swarm :
# empreinte htpasswd). Appliqué juste avant le déploiement (« swarm.sh dashboard-password --keep »).
TF_SECRET=secrets/traefik_dashboard_password
tf_write_secret() {  # tf_write_secret MOT_DE_PASSE : écriture atomique, 0600
  local tmp
  (umask 077; mkdir -p secrets); chmod 700 secrets
  tmp=$(umask 077; mktemp secrets/.traefik.XXXXXX)
  printf '%s' "$1" >"$tmp"; chmod 600 "$tmp"; mv "$tmp" "$TF_SECRET"
}
gf_swarm_apply() {  # gf_swarm_apply NOM : compte de $GF_SECRET appliqué au Grafana déployé (Swarm, nœud data = ici)
  local new=$1 pass cid i url u login="" email esc
  url="http://127.0.0.1:$(grep -h '^GRAFANA_PORT=' deploy/swarm/local.override.env deploy/swarm/local.env 2>/dev/null | head -n1 | cut -d= -f2)"
  [ "$url" != "http://127.0.0.1:" ] || url=http://127.0.0.1:3000
  [ -z "${PROD_GRAFANA_HOST:-}" ] || url=https://$PROD_GRAFANA_HOST   # production : par Traefik (APP_CURL : ce serveur)
  pass=$(cat "$GF_SECRET")
  for i in $(seq 1 "${MAM_GRAFANA_WAIT:-30}"); do
    cid=$(docker ps -q --filter name=mam_grafana --filter status=running | head -n1)
    [ -n "$cid" ] && curl -fsS -m 5 "${APP_CURL[@]}" "$url/api/health" >/dev/null 2>&1 && break
    cid=; sleep "${MAM_DEPLOY_POLL:-4}"
  done
  if [ -z "$cid" ]; then
    warn "Grafana non joignable : compte non appliqué. Plus tard : scripts/install.sh --swarm --reset-grafana-credentials --no-build"
    pass=; return 0
  fi
  if ! printf '%s\n' "$pass" | docker exec -i "$cid" grafana cli admin reset-admin-password --password-from-stdin >/dev/null 2>&1; then
    warn "mot de passe Grafana non appliqué (grafana cli) : docker exec -i $cid grafana cli admin reset-admin-password --password-from-stdin"
    pass=; return 0
  fi
  ok "mot de passe de l'administrateur Grafana appliqué"
  # Nom : identifiant actuel retrouvé avec le nouveau mot de passe (identifiants passés à curl par l'entrée standard).
  esc=${pass//\\/\\\\}; esc=${esc//\"/\\\"}
  for u in "$new" "$GF_SWARM_OLD_USER" admin; do
    login=$(printf 'user = "%s:%s"\n' "${u//\"/\\\"}" "$esc" | curl -fsS -m 5 "${APP_CURL[@]}" -K - "$url/api/user" 2>/dev/null \
      | sed -n 's/.*"login":"\([^"]*\)".*/\1/p') && [ -n "$login" ] && break
  done
  if [ -z "$login" ]; then warn "connexion Grafana impossible après changement du mot de passe : vérifier dans l'interface."
  elif [ "$login" != "$new" ]; then
    email=$(printf 'user = "%s:%s"\n' "$login" "$esc" | curl -fsS -m 5 "${APP_CURL[@]}" -K - "$url/api/user" 2>/dev/null | sed -n 's/.*"email":"\([^"]*\)".*/\1/p' || true)
    if printf 'user = "%s:%s"\n' "$login" "$esc" | curl -fsS -m 5 "${APP_CURL[@]}" -K - -X PUT -H 'Content-Type: application/json' \
         --data "{\"login\":\"$new\",\"name\":\"$new\",\"email\":\"${email:-$new@localhost}\"}" "$url/api/user" >/dev/null 2>&1
    then ok "administrateur Grafana renommé : $login → $new"
    else warn "nom Grafana inchangé ($login) : le renommer dans Grafana (Profil)."; fi
  fi
  pass= esc=
}
