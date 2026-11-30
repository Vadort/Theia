#!/usr/bin/env bash
# Nettoyage des DONNÉES de l'ancienne pile de logs Elasticsearch / Kibana / Filebeat (remplacée par Loki).
#
#   scripts/elastic-logs-cleanup.sh            inventaire seul (aucune modification) : ce qui serait supprimé, et sa taille
#   scripts/elastic-logs-cleanup.sh --apply    suppression, après confirmation (--yes : sans question)
#
# Supprimé : data streams logs-mam-* (anciens logs des services), index système de Kibana (.kibana*), modèle d'index
# logs-mam et politique de rétention mam-logs. JAMAIS touché : l'index de recherche des médias (alias ES_INDEX_ALIAS,
# « mam-assets » par défaut) et tout autre index. Les logs supprimés ne sont pas récupérables : ils ne sont pas repris
# dans Loki (Loki collecte à partir de son installation).
#
# Le mot de passe « elastic » reste dans le conteneur Elasticsearch (variable ELASTIC_PASSWORD) : il n'est ni lu ici,
# ni passé en argument, ni affiché. À lancer depuis le dossier du dépôt (Docker Compose).
set -euo pipefail
cd "$(dirname "$0")/.."
APPLY=0 YES=0
for a in "$@"; do
  case "$a" in
    --apply) APPLY=1 ;;
    -y|--yes) YES=1 ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "option inconnue : $a" >&2; exit 2 ;;
  esac
done

es() {  # es MÉTHODE CHEMIN : requête dans le conteneur, identifiants lus sur place
  docker compose exec -T elasticsearch sh -c 'curl -s -u "elastic:$ELASTIC_PASSWORD" -X "$1" "http://localhost:9200$2"' _ "$1" "$2"
}

docker compose ps --status running elasticsearch -q | grep -q . || { echo "Elasticsearch n'est pas démarré (docker compose up -d elasticsearch)." >&2; exit 1; }
ALIAS=$(grep -m1 '^ES_INDEX_ALIAS=' .env 2>/dev/null | cut -d= -f2-); ALIAS=${ALIAS:-mam-assets}

echo "Index de recherche des médias (conservé) :"
es GET "/_cat/aliases/$ALIAS?h=alias,index&s=index" | sed 's/^/  /'
echo
echo "Anciens logs Elasticsearch (data streams logs-mam-*) :"
es GET "/_cat/indices/.ds-logs-mam-*?h=index,docs.count,store.size&s=index&expand_wildcards=all" | sed 's/^/  /' || true
echo "Index de Kibana (.kibana*) :"
es GET "/_cat/indices/.kibana*?h=index,docs.count,store.size&s=index&expand_wildcards=all" | sed 's/^/  /' || true
TOTAL=$(es GET "/_cat/indices/.ds-logs-mam-*,.kibana*?h=store.size&bytes=b&expand_wildcards=all" | awk '{s+=$1} END {printf "%.1f Mo", s/1048576}')
echo "Espace total récupérable : $TOTAL"

if [ "$APPLY" = 0 ]; then
  echo
  echo "Inventaire seul : rien n'a été supprimé. Pour supprimer : scripts/elastic-logs-cleanup.sh --apply"
  exit 0
fi
if [ "$YES" = 0 ]; then
  [ -t 0 ] || { echo "Confirmation requise : relancer avec --yes en mode non interactif." >&2; exit 1; }
  read -r -p "Supprimer définitivement ces anciens logs et les index de Kibana ? [o/N] " r
  [[ "$r" =~ ^[oOyY] ]] || { echo "Abandon : rien n'a été supprimé."; exit 0; }
fi
# Suppressions par nom exact (Elasticsearch refuse les jokers pour les suppressions : destructive_requires_name).
# Data streams (anciens logs, journal d'événements de Kibana) : supprimés en tant que data streams, l'index d'écriture
# d'un data stream (.ds-…) ne pouvant pas être supprimé directement.
for ds in $(es GET "/_data_stream/logs-mam-*,.kibana*?expand_wildcards=all" | grep -o '"name":"\(logs-mam-\|\.kibana\)[^"]*"' | cut -d'"' -f4); do
  printf '  data stream %s : ' "$ds"; es DELETE "/_data_stream/$ds"; echo
done
# Index de Kibana : index système « restreints », refusés même au super-utilisateur « elastic ». Seul un rôle les
# autorisant explicitement (allow_restricted_indices) peut les supprimer : rôle et compte temporaires limités à
# .kibana*, mot de passe aléatoire généré et utilisé dans le conteneur (jamais affiché), supprimés aussitôt après.
# (L'API _features/_reset n'est pas utilisée : elle efface aussi l'index de sécurité, donc tous les comptes.)
mapfile -t KIDX < <(es GET "/_cat/indices/.kibana*?h=index&expand_wildcards=all" | grep -v '^\.ds-')
if [ ${#KIDX[@]} -gt 0 ]; then
  docker compose exec -T elasticsearch sh -c '
    U=http://localhost:9200; R=mam_tmp_kibana_cleanup; T=mam-tmp-kibana-cleanup
    P=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d " \n")
    adm() { printf "user = \"elastic:%s\"\n" "$ELASTIC_PASSWORD" | curl -s -K - -H "Content-Type: application/json" "$@" >/dev/null; }
    adm -X PUT "$U/_security/role/$R" -d "{\"indices\":[{\"names\":[\".kibana*\"],\"privileges\":[\"delete_index\",\"view_index_metadata\"],\"allow_restricted_indices\":true}]}"
    adm -X PUT "$U/_security/user/$T" -d "{\"password\":\"$P\",\"roles\":[\"$R\"]}"
    for idx in "$@"; do
      printf "  index %s : " "$idx"; printf "user = \"%s:%s\"\n" "$T" "$P" | curl -s -K - -X DELETE "$U/$idx"; echo
    done
    adm -X DELETE "$U/_security/user/$T"; adm -X DELETE "$U/_security/role/$R"' _ "${KIDX[@]}"
fi
printf '  modèle logs-mam : '; es DELETE "/_index_template/logs-mam"; echo
printf '  politique mam-logs : '; es DELETE "/_ilm/policy/mam-logs"; echo
echo "Index de recherche après nettoyage (doit être inchangé) :"
es GET "/_cat/aliases/$ALIAS?h=alias,index" | sed 's/^/  /'
