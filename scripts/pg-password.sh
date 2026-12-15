#!/usr/bin/env bash
# Aligne le mot de passe du rôle PostgreSQL de l'application sur la configuration actuelle, quand l'api, l'ingest…
# échouent avec « password authentication failed for user "mam" » : PostgreSQL garde le mot de passe fixé à la création
# de son volume (pgdata), même après un changement du .env ou une régénération des secrets Swarm.
#
#   scripts/pg-password.sh        Compose : mot de passe de DATABASE_URL (.env) ;
#                                 Swarm : secret mam_postgres_password (à lancer sur le nœud qui exécute mam_postgres)
#
# La modification passe par la connexion locale du conteneur PostgreSQL (sans mot de passe) ; le mot de passe n'est
# jamais affiché ni passé en argument de commande sur l'hôte. Les données ne sont pas touchées.
set -euo pipefail
cd "$(dirname "$0")/.."
die() { printf 'erreur : %s\n' "$*" >&2; exit 1; }
# Dans le conteneur : mot de passe sur l'entrée standard, puis ALTER ROLE par psql (variables psql : aucune injection).
ALTER='P=$(cat); [ -n "$P" ] || { echo "mot de passe vide" >&2; exit 1; }
printf "%s\n" "ALTER ROLE :\"u\" PASSWORD :'"'"'pw'"'"';" | psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v u="$POSTGRES_USER" -v pw="$P"'

C=$(docker ps -q --filter label=com.docker.swarm.service.name=mam_postgres --filter status=running 2>/dev/null | head -n1 || true)
if [ -n "$C" ]; then
  docker exec "$C" sh -c "cat /run/secrets/postgres_password | { $ALTER; }" \
    || die "modification refusée (journal ci-dessus)"
  echo "OK mot de passe du rôle PostgreSQL aligné sur le secret mam_postgres_password"
  echo "redémarrer les services concernés : docker service update --force mam_api mam_ingest mam_search-sync"
  echo "comptes de supervision (postgres-exporter) : scripts/swarm.sh setup"
elif [ -f .env ] && C=$(docker compose ps -q postgres 2>/dev/null | head -n1) && [ -n "$C" ]; then
  url=$(grep -E '^DATABASE_URL=' .env | tail -n1 | cut -d= -f2-)
  [[ "$url" =~ ^[a-z+]+://[^:/@]+:([^@]+)@ ]] || die "DATABASE_URL du .env sans mot de passe lisible"
  pw=${BASH_REMATCH[1]}
  [[ "$pw" != *%* ]] || die "mot de passe encodé (%) dans DATABASE_URL : non pris en charge, le modifier à la main"
  printf '%s' "$pw" | docker compose exec -T postgres sh -c "$ALTER" || die "modification refusée (journal ci-dessus)"
  [ "$(grep -E '^POSTGRES_PASSWORD=' .env | tail -n1 | cut -d= -f2-)" = "$pw" ] \
    || echo "attention : POSTGRES_PASSWORD du .env diffère de DATABASE_URL (sans effet sur une base existante ; à harmoniser)"
  echo "OK mot de passe du rôle PostgreSQL aligné sur DATABASE_URL (.env)"
  echo "redémarrer : docker compose up -d"
else
  die "aucun conteneur PostgreSQL de Theia sur ce nœud (Swarm : lancer sur le nœud de mam_postgres, docker service ps mam_postgres)"
fi
