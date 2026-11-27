#!/usr/bin/env bash
# Préparation des logs dans Kibana (pile Compose). Idempotent : peut être relancé.
#   scripts/logs-setup.sh               comptes et rôles Elasticsearch, rétention (ILM), modèle d'index
#   scripts/logs-setup.sh --dashboard   import de la vue de données, des recherches et du tableau de bord
#
# Comptes (mots de passe lus dans .env, jamais affichés ni passés en argument de commande) :
#   kibana_system   compte intégré utilisé par le serveur Kibana ;
#   $FILEBEAT_USER  écriture seule dans logs-mam-* (défaut mam-filebeat) ;
#   $KIBANA_USER    consultation (défaut mam-logs) : interface Kibana (kibana_admin) + lecture de logs-mam-*.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] || { echo "ERREUR .env absent" >&2; exit 1; }
env_get() { grep -m1 "^$1=" .env | cut -d= -f2- || true; }
KIBANA_SYSTEM_PASSWORD=$(env_get KIBANA_SYSTEM_PASSWORD)
FILEBEAT_USER=$(env_get FILEBEAT_USER); FILEBEAT_USER=${FILEBEAT_USER:-mam-filebeat}
FILEBEAT_PASSWORD=$(env_get FILEBEAT_PASSWORD)
KIBANA_USER=$(env_get KIBANA_USER); KIBANA_USER=${KIBANA_USER:-mam-logs}
KIBANA_USER_PASSWORD=$(env_get KIBANA_USER_PASSWORD)
RETENTION=$(env_get LOGS_RETENTION_DAYS); RETENTION=${RETENTION:-7}
KIBANA_URL=${KIBANA_URL:-http://localhost:5601}
for v in KIBANA_SYSTEM_PASSWORD FILEBEAT_PASSWORD KIBANA_USER_PASSWORD; do
  val=${!v}; [ ${#val} -ge 12 ] || { echo "ERREUR $v absent ou trop court (12 caractères minimum) dans .env" >&2; exit 1; }
done
[[ "$RETENTION" =~ ^[0-9]+$ ]] || { echo "ERREUR LOGS_RETENTION_DAYS doit être un nombre de jours" >&2; exit 1; }
export KIBANA_SYSTEM_PASSWORD FILEBEAT_PASSWORD KIBANA_USER_PASSWORD

ok() { printf 'OK   %s\n' "$*"; }
ko() { printf 'KO   %s\n' "$*" >&2; exit 1; }

# Requête Elasticsearch depuis son conteneur : authentification par $ELASTIC_PASSWORD du conteneur,
# corps JSON lu sur stdin. Affiche le code HTTP ; le corps de la réponse est écarté.
es() {
  docker compose exec -T elasticsearch sh -c \
    'curl -sS -o /dev/null -w "%{http_code}" -u "elastic:$ELASTIC_PASSWORD" -X "$0" -H "Content-Type: application/json" --data-binary @- "http://localhost:9200$1"' \
    "$1" "$2"
}
expect_2xx() { local code; code=$(cat); [[ "$code" =~ ^2 ]] || ko "$1 (HTTP $code)"; ok "$1"; }
password_body() { python3 -c 'import json,os,sys; print(json.dumps({"password": os.environ[sys.argv[1]], **json.loads(sys.argv[2] or "{}")}))' "$1" "${2:-}"; }

setup_elasticsearch() {
  password_body KIBANA_SYSTEM_PASSWORD | es POST /_security/user/kibana_system/_password | expect_2xx "mot de passe du compte kibana_system"

  es PUT /_security/role/mam_logs_writer <<'JSON' | expect_2xx "rôle mam_logs_writer (écriture seule)"
{"cluster": ["monitor"],
 "indices": [{"names": ["logs-mam-*"], "privileges": ["create_doc", "auto_configure"]}]}
JSON
  es PUT /_security/role/mam_logs_reader <<'JSON' | expect_2xx "rôle mam_logs_reader (lecture des logs)"
{"indices": [{"names": ["logs-mam-*"], "privileges": ["read", "view_index_metadata"]}]}
JSON
  password_body FILEBEAT_PASSWORD '{"roles": ["mam_logs_writer"], "full_name": "Filebeat Theia"}' \
    | es PUT "/_security/user/$FILEBEAT_USER" | expect_2xx "compte $FILEBEAT_USER"
  password_body KIBANA_USER_PASSWORD '{"roles": ["kibana_admin", "mam_logs_reader"], "full_name": "Consultation des logs Theia"}' \
    | es PUT "/_security/user/$KIBANA_USER" | expect_2xx "compte $KIBANA_USER"

  es PUT /_ilm/policy/mam-logs <<JSON | expect_2xx "rétention : suppression après $RETENTION jour(s)"
{"policy": {"phases": {
  "hot": {"actions": {"rollover": {"max_age": "1d", "max_primary_shard_size": "1gb"}}},
  "delete": {"min_age": "${RETENTION}d", "actions": {"delete": {}}}}}}
JSON
  # Modèle propre à Theia, prioritaire sur le modèle intégré logs-*-* (mêmes mappings ECS), sans réplique
  # (nœud unique) et avec la politique de rétention ci-dessus.
  es PUT /_index_template/logs-mam <<'JSON' | expect_2xx "modèle d'index logs-mam-* (data stream)"
{"index_patterns": ["logs-mam-*"], "priority": 200, "data_stream": {},
 "composed_of": ["logs@mappings", "logs@settings", "ecs@mappings"],
 "ignore_missing_component_templates": ["logs@mappings", "logs@settings", "ecs@mappings"],
 "template": {"settings": {"index.lifecycle.name": "mam-logs", "index.number_of_replicas": 0}},
 "_meta": {"description": "Logs des conteneurs Theia (Filebeat), voir scripts/logs-setup.sh"}}
JSON
  # Data stream existant : appliquer aussi la rétention à ses index actuels.
  es PUT '/logs-mam-*/_settings?allow_no_indices=true&expand_wildcards=all' <<'JSON' >/dev/null || true
{"index": {"lifecycle": {"name": "mam-logs"}, "number_of_replicas": 0}}
JSON
  echo "Démarrer ensuite Kibana et Filebeat, puis : scripts/logs-setup.sh --dashboard"
}

setup_dashboard() {
  local code=""
  for _ in $(seq 60); do
    code=$(printf 'user = "%s:%s"\n' "$KIBANA_USER" "$KIBANA_USER_PASSWORD" \
      | curl -sS -K - -o /dev/null -w '%{http_code}' "$KIBANA_URL/api/status" 2>/dev/null || true)
    [ "$code" = 200 ] && break; sleep 5
  done
  [ "$code" = 200 ] || ko "Kibana ne répond pas sur $KIBANA_URL avec le compte $KIBANA_USER (HTTP $code)"
  ok "Kibana disponible"
  local out
  out=$(printf 'user = "%s:%s"\n' "$KIBANA_USER" "$KIBANA_USER_PASSWORD" \
    | curl -sS -K - -H 'kbn-xsrf: mam' --form file=@deploy/logs/kibana-objects.ndjson \
        "$KIBANA_URL/api/saved_objects/_import?overwrite=true")
  python3 -c 'import json,sys; r=json.loads(sys.argv[1]); print("Kibana :", r.get("successCount", 0), "objet(s) importé(s)"); errs=r.get("errors") or ([r] if "statusCode" in r else []); [print("  erreur :", e) for e in errs]; sys.exit(1 if errs or not r.get("success") else 0)' "$out" \
    || ko "import du tableau de bord"
  ok "vue de données, recherches et tableau de bord « Theia — logs »"
}

if [ "${1:-}" = "--dashboard" ]; then setup_dashboard; else setup_elasticsearch; fi
