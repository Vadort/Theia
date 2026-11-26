#!/usr/bin/env bash
# Secrets de la supervision Kubernetes (idempotent). Génère des valeurs aléatoires pour les clés absentes,
# conserve celles qui existent déjà, n'affiche AUCUNE valeur et ne les passe jamais en argument de commande.
#
#   namespace mam        : mam-observability (comptes Kibana, Filebeat, Grafana, exporters ; clé de chiffrement Kibana)
#   namespace monitoring : grafana-admin (admin-user, admin-password) · mam-grafana-es (MAM_GRAFANA_ES_PASSWORD)
#
# Prérequis : secret mam-env déjà créé (README, déploiement Minikube). KUBECTL=… pour un autre binaire.
# Mot de passe administrateur de Grafana, à lire soi-même :
#   kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d; echo
set -euo pipefail
K=${KUBECTL:-kubectl}
NS=${MAM_NAMESPACE:-mam}
MON=${MONITORING_NAMESPACE:-monitoring}
umask 077
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT

$K get namespace "$NS" >/dev/null 2>&1 || { echo "ERREUR namespace $NS absent : déployer d'abord le MAM" >&2; exit 1; }
$K get secret mam-env -n "$NS" >/dev/null 2>&1 || { echo "ERREUR secret mam-env absent dans $NS (voir README)" >&2; exit 1; }
$K get namespace "$MON" >/dev/null 2>&1 || $K create namespace "$MON" >/dev/null

rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")'; }
# Valeur existante d'une clé (fichier), sinon nouvelle valeur aléatoire.
fill() {  # fill <namespace> <secret> <clé>
  local out="$TMP/$1.$2.$3"
  if $K get secret "$2" -n "$1" -o "jsonpath={.data.$3}" 2>/dev/null | base64 -d > "$out" 2>/dev/null && [ -s "$out" ]; then
    :
  else
    rand > "$out"
  fi
}
apply_secret() {  # apply_secret <namespace> <secret> <clé>...
  local ns=$1 name=$2; shift 2
  local args=()
  for key in "$@"; do fill "$ns" "$name" "$key"; args+=("--from-file=$key=$TMP/$ns.$name.$key"); done
  $K create secret generic "$name" -n "$ns" "${args[@]}" --dry-run=client -o yaml | $K apply -f - >/dev/null
  echo "OK   secret $ns/$name ($# clé(s), valeurs non affichées)"
}

apply_secret "$NS" mam-observability KIBANA_SYSTEM_PASSWORD KIBANA_ENCRYPTION_KEY FILEBEAT_PASSWORD \
  KIBANA_USER_PASSWORD GRAFANA_ES_PASSWORD ES_MONITOR_PASSWORD PG_MONITOR_PASSWORD
# Grafana lit le même mot de passe que le compte Elasticsearch mam-grafana.
cp "$TMP/$NS.mam-observability.GRAFANA_ES_PASSWORD" "$TMP/$MON.mam-grafana-es.MAM_GRAFANA_ES_PASSWORD"
$K create secret generic mam-grafana-es -n "$MON" --from-file=MAM_GRAFANA_ES_PASSWORD="$TMP/$MON.mam-grafana-es.MAM_GRAFANA_ES_PASSWORD" \
  --dry-run=client -o yaml | $K apply -f - >/dev/null
echo "OK   secret $MON/mam-grafana-es"
printf 'admin' > "$TMP/admin-user"
fill "$MON" grafana-admin admin-password
$K create secret generic grafana-admin -n "$MON" --from-file=admin-user="$TMP/admin-user" \
  --from-file=admin-password="$TMP/$MON.grafana-admin.admin-password" --dry-run=client -o yaml | $K apply -f - >/dev/null
echo "OK   secret $MON/grafana-admin (compte « admin », mot de passe aléatoire non affiché)"
