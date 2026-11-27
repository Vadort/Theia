"""Préparation de la supervision (`python -m mam.observability_setup`) : job Swarm
`scripts/swarm.sh setup`, ou `docker compose --profile setup run --rm observability-setup` (Compose).

Idempotent : peut être relancé. Mots de passe lus dans l'environnement (ou fichiers *_FILE : secrets
Swarm), jamais affichés, journalisés ni passés en argument de commande.

Elasticsearch (compte `elastic`, ES_PASSWORD) :
- `kibana_system` : mot de passe du serveur Kibana ;
- `mam-filebeat` : écriture seule dans logs-mam-* ; `mam-logs` : consultation dans Kibana ;
- `mam-grafana` : lecture seule de logs-mam-* et santé du cluster (source de logs de Grafana) ;
- `mam-es-monitor` : statistiques du cluster et des index (exporter Prometheus) ;
- politique de rétention `mam-logs` (LOGS_RETENTION_DAYS, défaut 7) et modèle d'index logs-mam-*.
PostgreSQL (compte de Theia, DATABASE_URL) : rôle `mam_monitor` membre de pg_monitor (statistiques seulement).
Kibana : import de la vue de données, des recherches et du tableau de bord « Theia — logs » (KIBANA_OBJECTS).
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
    "mam_logs_writer": {"cluster": ["monitor"], "indices": [{"names": ["logs-mam-*"], "privileges": ["create_doc", "auto_configure"]}]},
    "mam_logs_reader": {"indices": [{"names": ["logs-mam-*"], "privileges": ["read", "view_index_metadata"]}]},
    "mam_es_monitor": {"cluster": ["monitor"], "indices": [{"names": ["*"], "privileges": ["monitor"], "allow_restricted_indices": False}]},
    # Version et santé du cluster (GET /), demandées par la source Elasticsearch de Grafana : aucune donnée.
    "mam_cluster_info": {"cluster": ["monitor"]},
}
USERS = {   # utilisateur → (variable du mot de passe, rôles, nom complet)
    "mam-filebeat": ("FILEBEAT_PASSWORD", ["mam_logs_writer"], "Filebeat Theia"),
    "mam-logs": ("KIBANA_USER_PASSWORD", ["kibana_admin", "mam_logs_reader"], "Consultation des logs Theia"),
    "mam-grafana": ("GRAFANA_ES_PASSWORD", ["mam_logs_reader", "mam_cluster_info"], "Grafana (lecture des logs)"),
    "mam-es-monitor": ("ES_MONITOR_PASSWORD", ["mam_es_monitor"], "Exporter Prometheus Elasticsearch"),
}
REQUIRED = ["ES_PASSWORD", "KIBANA_SYSTEM_PASSWORD", *[v[0] for v in USERS.values()], "PG_MONITOR_PASSWORD"]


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


def setup_elasticsearch(es: Http, retention_days: int, sleep=time.sleep) -> None:
    wait_for(lambda: es.call("GET", "/_cluster/health?wait_for_status=yellow&timeout=5s")[0] == 200,
             "Elasticsearch", sleep=sleep)
    _ok("mot de passe de kibana_system",
        es.call("POST", "/_security/user/kibana_system/_password", {"password": _secret("KIBANA_SYSTEM_PASSWORD")})[0])
    for role, body in ROLES.items():
        _ok(f"rôle {role}", es.call("PUT", f"/_security/role/{role}", body)[0])
    for user, (var, roles, full_name) in USERS.items():
        _ok(f"compte {user}", es.call("PUT", f"/_security/user/{user}",
                                      {"password": _secret(var), "roles": roles, "full_name": full_name})[0])
    _ok(f"rétention des logs : {retention_days} jour(s)", es.call("PUT", "/_ilm/policy/mam-logs", {"policy": {"phases": {
        "hot": {"actions": {"rollover": {"max_age": "1d", "max_primary_shard_size": "1gb"}}},
        "delete": {"min_age": f"{retention_days}d", "actions": {"delete": {}}}}}})[0])
    _ok("modèle d'index logs-mam-*", es.call("PUT", "/_index_template/logs-mam", {
        "index_patterns": ["logs-mam-*"], "priority": 200, "data_stream": {},
        "composed_of": ["logs@mappings", "logs@settings", "ecs@mappings"],
        "ignore_missing_component_templates": ["logs@mappings", "logs@settings", "ecs@mappings"],
        "template": {"settings": {"index.lifecycle.name": "mam-logs", "index.number_of_replicas": 0}},
        "_meta": {"description": "Logs des conteneurs Theia (Filebeat), voir mam/observability_setup.py"}})[0])


def setup_postgres(database_url: str, connect=None) -> None:
    import psycopg
    from psycopg import sql
    url = database_url.replace("postgresql+psycopg://", "postgresql://")
    connect = connect or psycopg.connect
    with connect(url, autocommit=True, connect_timeout=10) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'mam_monitor'").fetchone()
        verb = "ALTER" if exists else "CREATE"
        conn.execute(sql.SQL(verb + " ROLE mam_monitor WITH LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE")
                     .format(sql.Literal(_secret("PG_MONITOR_PASSWORD"))))
        conn.execute("GRANT pg_monitor TO mam_monitor")
    log.info("OK rôle PostgreSQL mam_monitor (pg_monitor)")


def import_kibana_objects(kibana: Http, path: str, sleep=time.sleep) -> None:
    wait_for(lambda: kibana.call("GET", "/api/status")[0] == 200, "Kibana", sleep=sleep)
    with open(path, "rb") as f:
        payload = f.read()
    boundary = "mam-observability-setup"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"objects.ndjson\"\r\n"
            f"Content-Type: application/ndjson\r\n\r\n").encode() + payload + f"\r\n--{boundary}--\r\n".encode()
    status, out = kibana.call("POST", "/api/saved_objects/_import?overwrite=true", raw=body,
                              headers={"kbn-xsrf": "mam"}, content_type=f"multipart/form-data; boundary={boundary}")
    result = json.loads(out or b"{}")
    if status != 200 or not result.get("success"):
        raise SetupError(f"import Kibana : HTTP {status}, {len(result.get('errors') or [])} erreur(s)")
    log.info("OK Kibana : %d objet(s) importé(s)", result.get("successCount", 0))


def main(argv: list[str] | None = None) -> int:
    configure_logging("observability-setup")
    try:
        for name in REQUIRED:
            _secret(name)
        retention = int(os.environ.get("LOGS_RETENTION_DAYS", "7"))
        if retention < 1:
            raise SetupError("LOGS_RETENTION_DAYS doit être un nombre de jours ≥ 1")
        setup_elasticsearch(Http(os.environ.get("ES_URL", "http://elasticsearch:9200"), "elastic", _secret("ES_PASSWORD")), retention)
        setup_postgres(os.environ["DATABASE_URL"])
        objects = os.environ.get("KIBANA_OBJECTS")
        if objects:
            import_kibana_objects(Http(os.environ.get("KIBANA_URL", "http://kibana:5601"), "mam-logs",
                                       _secret("KIBANA_USER_PASSWORD")), objects)
    except SetupError as exc:
        log.error("préparation de la supervision (comptes, rôles, modèles de logs) interrompue : %s", exc, extra={"event": "observability_setup_failed", "action": "corriger la cause indiquée puis relancer la préparation de la supervision"})
        return 1
    log.info("supervision préparée")
    return 0


if __name__ == "__main__":
    sys.exit(main())
