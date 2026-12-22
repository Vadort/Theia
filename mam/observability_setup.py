"""Préparation de la supervision (`python -m mam.observability_setup`) : job Swarm
`scripts/swarm.sh setup`, ou `docker compose --profile setup run --rm observability-setup` (Compose).

Idempotent : peut être relancé. Mots de passe lus dans l'environnement (ou fichiers *_FILE : secrets
Swarm), jamais affichés, journalisés ni passés en argument de commande.

Elasticsearch (compte `elastic`, ES_PASSWORD ; Elasticsearch ne sert plus qu'à la recherche des médias) :
- `mam-es-monitor` : statistiques du cluster et des index (exporter Prometheus) ;
- comptes et rôles de l'ancienne pile de logs (Kibana, Filebeat, lecture Grafana) supprimés s'ils existent : les logs
  sont désormais dans Loki. Les DONNÉES de logs Elasticsearch ne sont jamais supprimées ici (voir
  scripts/elastic-logs-cleanup.sh, à lancer explicitement).
PostgreSQL (compte de Theia, DATABASE_URL) : rôle `mam_monitor` membre de pg_monitor (statistiques seulement).
"""
import base64
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request

from mam.logs import configure_logging

log = logging.getLogger("mam.observability_setup")

ROLES = {
    "mam_es_monitor": {"cluster": ["monitor"], "indices": [{"names": ["*"], "privileges": ["monitor"], "allow_restricted_indices": False}]},
}
USERS = {   # utilisateur → (variable du mot de passe, rôles, nom complet)
    "mam-es-monitor": ("ES_MONITOR_PASSWORD", ["mam_es_monitor"], "Exporter Prometheus Elasticsearch"),
}
# Ancienne pile de logs Elasticsearch / Kibana / Filebeat (remplacée par Loki) : identifiants sans usage, supprimés.
OBSOLETE_USERS = ("mam-filebeat", "mam-logs", "mam-grafana")
OBSOLETE_ROLES = ("mam_logs_writer", "mam_logs_reader", "mam_cluster_info")
REQUIRED = ["ES_PASSWORD", *[v[0] for v in USERS.values()], "PG_MONITOR_PASSWORD"]


class SetupError(Exception):
    pass


def _secret(name: str) -> str:
    value = os.environ.get(name, "")
    if len(value) < 12:
        raise SetupError(f"{name} absent ou trop court (12 caractères minimum) dans les secrets")
    return value


class Http:
    def __init__(self, base: str, user: str, password: str, opener=urllib.request.urlopen):
        self.base, self.opener = base.rstrip("/"), opener
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    def call(self, method: str, path: str, body=None, headers=None, raw: bytes | None = None,
             content_type: str = "application/json") -> tuple[int, bytes]:
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        h = {"Authorization": self.auth, **(headers or {})}
        if data is not None:
            h["Content-Type"] = content_type
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with self.opener(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()


def _ok(step: str, status: int) -> None:
    if not 200 <= status < 300:
        raise SetupError(f"{step} : HTTP {status}")
    log.info("OK %s", step)


def wait_for(check, what: str, attempts: int = 120, delay: float = 5.0, sleep=time.sleep) -> None:
    for _ in range(attempts):
        try:
            if check():
                return
        except Exception:
            pass
        sleep(delay)
    raise SetupError(f"{what} ne répond pas")


def setup_elasticsearch(es: Http, sleep=time.sleep) -> None:
    wait_for(lambda: es.call("GET", "/_cluster/health?wait_for_status=yellow&timeout=5s")[0] == 200,
             "Elasticsearch", sleep=sleep)
    for role, body in ROLES.items():
        _ok(f"rôle {role}", es.call("PUT", f"/_security/role/{role}", body)[0])
    for user, (var, roles, full_name) in USERS.items():
        _ok(f"compte {user}", es.call("PUT", f"/_security/user/{user}",
                                      {"password": _secret(var), "roles": roles, "full_name": full_name})[0])
    remove_obsolete_accounts(es)


def remove_obsolete_accounts(es: Http) -> None:
    """Comptes et rôles de l'ancienne pile de logs : supprimés (404 = déjà absent). Aucune donnée touchée."""
    for kind, names in (("user", OBSOLETE_USERS), ("role", OBSOLETE_ROLES)):
        for name in names:
            status = es.call("DELETE", f"/_security/{kind}/{name}")[0]
            if status not in (200, 404):
                raise SetupError(f"suppression de l'ancien {kind} {name} : HTTP {status}")
            if status == 200:
                log.info("OK ancien %s %s supprimé (logs désormais dans Loki)", "compte" if kind == "user" else "rôle", name)


def setup_postgres(database_url: str, connect=None) -> None:
    import psycopg
    from psycopg import sql
    url = database_url.replace("postgresql+psycopg://", "postgresql://")
    connect = connect or psycopg.connect
    from mam.db import failover_args
    with connect(url, autocommit=True, connect_timeout=10, **failover_args(database_url)) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'mam_monitor'").fetchone()
        verb = "ALTER" if exists else "CREATE"
        conn.execute(sql.SQL(verb + " ROLE mam_monitor WITH LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE")
                     .format(sql.Literal(_secret("PG_MONITOR_PASSWORD"))))
        conn.execute("GRANT pg_monitor TO mam_monitor")
    log.info("OK rôle PostgreSQL mam_monitor (pg_monitor)")


def main(argv: list[str] | None = None) -> int:
    configure_logging("observability-setup")
    try:
        for name in REQUIRED:
            _secret(name)
        setup_elasticsearch(Http(os.environ.get("ES_URL", "http://elasticsearch:9200"), "elastic", _secret("ES_PASSWORD")))
        setup_postgres(os.environ["DATABASE_URL"])
    except SetupError as exc:
        log.error("préparation de la supervision (comptes et rôles) interrompue : %s", exc, extra={"event": "observability_setup_failed", "action": "corriger la cause indiquée puis relancer la préparation de la supervision"})
        return 1
    log.info("supervision préparée")
    return 0


if __name__ == "__main__":
    sys.exit(main())
