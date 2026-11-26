#!/usr/bin/env bash
# Vérification du socle de bout en bout (point P0-5 du rapport de résilience).
#   1. migrations sur un vrai PostgreSQL jetable (tests/test_migrations.py)
#   2. pile Compose : /ready, création d'un utilisateur, import d'une vidéo, indexation, vignette + proxy
#   3. persistance Redis (AOF) après redémarrage
#   4. rendu des piles Docker Swarm (docker stack config)
# Prérequis : Docker démarré, .env présent, ffmpeg, curl, .venv avec les dépendances de dev.
set -euo pipefail
cd "$(dirname "$0")/.."

API=http://localhost:8000
PG_TEST=mam-verify-pg
TMP=$(mktemp -d)
ok() { printf '\033[32mOK\033[0m   %s\n' "$*"; }
ko() { printf '\033[31mKO\033[0m   %s\n' "$*"; exit 1; }
cleanup() { docker rm -f "$PG_TEST" >/dev/null 2>&1 || true; rm -rf "$TMP"; }
trap cleanup EXIT

[ -f .env ] || ko ".env absent : cp .env.example .env puis changer les mots de passe"
# .env n'est pas un script shell (valeurs avec espaces, ex. ES_JAVA_OPTS) : lecture des seules variables utiles.
env_get() { grep -m1 "^$1=" .env | cut -d= -f2- || true; }
POSTGRES_USER=$(env_get POSTGRES_USER); POSTGRES_DB=$(env_get POSTGRES_DB)
ES_PASSWORD=$(env_get ES_PASSWORD); ES_INDEX_ALIAS=$(env_get ES_INDEX_ALIAS)

echo "== 1. Migrations sur PostgreSQL réel"
docker run -d --rm --name "$PG_TEST" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=mam_test -p 55432:5432 postgres:16-alpine >/dev/null
for _ in $(seq 60); do docker exec "$PG_TEST" pg_isready -U postgres -d mam_test >/dev/null 2>&1 && break; sleep 1; done
sleep 1
TEST_DATABASE_URL=postgresql+psycopg://postgres:test@localhost:55432/mam_test \
  .venv/bin/pytest -q -rs tests/test_migrations.py | tee "$TMP/mig.txt"
grep -q "skipped" "$TMP/mig.txt" && ko "tests de migration ignorés"
ok "migrations 0001→0004 aller/retour et modèle == migrations"

echo "== 2. Pile Compose"
docker compose up -d --build
for _ in $(seq 90); do curl -fsS "$API/ready" >/dev/null 2>&1 && break; sleep 2; done
curl -fsS "$API/ready" >/dev/null || ko "/ready ne répond pas 200 : docker compose logs api"
ok "/ready = 200"

EMAIL="verify-$(date +%s)@example.org"
PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
docker compose exec -T -e MAM_NEW_USER_PASSWORD="$PASSWORD" api python -m mam.cli create-user "$EMAIL" --admin >/dev/null  # droits sur tous les dossiers
TOKEN=$(curl -fsS -X POST "$API/auth/login" -H 'Content-Type: application/json' \
  -d "{\"email\":\"$EMAIL\",\"password\":\"$PASSWORD\"}" | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')
ok "connexion"

[ "$(curl -s -o /dev/null -w '%{http_code}' "$API/assets")" = 401 ] || ko "/assets accessible sans session"
ok "/assets refusé sans session"

ffmpeg -v error -f lavfi -i testsrc=duration=3:size=640x360:rate=25 -f lavfi -i sine=duration=3 \
  -shortest -pix_fmt yuv420p "$TMP/clip.mp4"
TITLE="verify-$(date +%s)"
ASSET=$(curl -fsS -H "Authorization: Bearer $TOKEN" -F title="$TITLE" -F file=@"$TMP/clip.mp4" "$API/assets" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
ok "import $ASSET"

status=""
for _ in $(seq 60); do
  status=$(curl -fsS -H "Authorization: Bearer $TOKEN" "$API/assets?title=$TITLE" \
    | python3 -c 'import sys,json; r=json.load(sys.stdin); r=r["items"]; print(r[0]["status"] if r else "")')
  [ "$status" = indexed ] || [ "$status" = failed ] && break; sleep 2
done
[ "$status" = indexed ] || ko "asset non indexé (statut : $status) : docker compose logs indexer"
ok "indexé"

psql_q() { docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "$1"; }
for _ in $(seq 90); do
  ready=$(psql_q "select count(*) from derivatives where asset_id='$ASSET' and status='ready'")
  [ "$ready" = 2 ] && break; sleep 2
done
[ "$ready" = 2 ] || ko "dérivés non prêts : $(psql_q "select kind||':'||status from derivatives where asset_id='$ASSET'")"
ok "vignette + proxy prêts"

es_status=""
for _ in $(seq 30); do
  es_status=$(docker compose exec -T elasticsearch curl -s -u "elastic:$ES_PASSWORD" \
    "http://localhost:9200/$ES_INDEX_ALIAS/_doc/$ASSET" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("_source",{}).get("status",""))' 2>/dev/null || true)
  [ "$es_status" = indexed ] && break; sleep 2
done
[ "$es_status" = indexed ] || ko "document absent ou périmé dans Elasticsearch : docker compose logs search-sync"
ok "asset synchronisé dans Elasticsearch"

psql_q "update users set is_active = false where email = '$EMAIL'" >/dev/null
ok "compte de vérification désactivé (aucun compte actif laissé derrière)"

echo "== 3. Persistance Redis"
[ "$(docker compose exec -T redis redis-cli CONFIG GET appendonly | tail -1)" = yes ] || ko "AOF désactivé"
docker compose exec -T redis redis-cli SET mam:verify:persist 1 >/dev/null
sleep 2  # appendfsync everysec
docker compose restart redis >/dev/null
for _ in $(seq 30); do docker compose exec -T redis redis-cli PING >/dev/null 2>&1 && break; sleep 1; done
[ "$(docker compose exec -T redis redis-cli GET mam:verify:persist)" = 1 ] || ko "donnée Redis perdue au redémarrage"
docker compose exec -T redis redis-cli DEL mam:verify:persist >/dev/null
ok "Redis conserve ses données au redémarrage"

echo "== 4. Pile Docker Swarm (rendu)"
if [ -f deploy/swarm/mam.env ]; then
  for env in local prod; do
    if [ "$env" = prod ] && [ ! -f deploy/swarm/production.env ]; then echo "SKIP production.env absent"; continue; fi
    MAM_TAG=verify scripts/swarm.sh render "$env" >"$TMP/stack-$env.yml" && ok "rendu de la pile $env ($(grep -c '^  [a-z][a-z-]*:$' "$TMP/stack-$env.yml") entrées)"
  done
else
  echo "SKIP deploy/swarm/mam.env absent (copier mam.env.example)"
fi
echo "Tout est vert."
