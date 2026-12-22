"""Réplique de PostgreSQL au déploiement (scripts/swarm.sh, stack.replica.yml) et connexion de l'application aux deux bases."""
import subprocess
from pathlib import Path

import pytest
import yaml

from mam.db import failover_args

REPO = Path(__file__).resolve().parents[1]
SWARM = REPO / "deploy/swarm"

FAKE_DOCKER = r"""#!/usr/bin/env bash
case "$*" in
  "node ls --filter node.label=mam.replica=true"*) cat "$D/replica" 2>/dev/null ;;
  "node ls --filter node.label=mam.ingest=true"*) echo "${INGEST:-worker1}" ;;
  "node ls --filter node.label=mam.data=true"*) echo manager ;;
  "node update --label-add mam.replica=true "*) echo "${@: -1}" > "$D/replica" ;;
  "service inspect mam_postgres-replica") [ -n "${DEPLOYED:-}" ] ;;
  *) exit 1 ;;
esac
"""


def run(tmp_path, code, **env):
    (tmp_path / "docker").write_text(FAKE_DOCKER)
    (tmp_path / "docker").chmod(0o755)
    swarm = tmp_path / "swarm"
    swarm.mkdir(exist_ok=True)
    script = (f"source <(sed -n '/^log()/p; /^die()/p; /^replica_wanted()/,/^cmd_db_switchover()/{{/^cmd_db_switchover()/!p}}' "
              f"{REPO}/scripts/swarm.sh); STACK=mam; SWARM_DIR={swarm}; "
              "workers() { echo $WORKERS; }; valid_node() { true; }; db_exec() { v=${1/-/_}; echo \"${!v}\"; }; " + code)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "D": str(tmp_path), "WORKERS": "a@w1", **env})


def host(tmp_path, **env):
    r = run(tmp_path, "ensure_replica; echo \"[$DB_REPLICA_HOST]\"", **env)
    return r.returncode, r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "", r.stdout + r.stderr


def test_replica_placed_on_the_ingest_worker_only_when_there_is_one(tmp_path):
    assert host(tmp_path, WORKERS="")[1] == "[]"                       # un seul serveur : pas de réplique
    assert host(tmp_path, INGEST="manager")[1] == "[]"                 # jamais sur la machine de la base
    assert host(tmp_path)[1] == "[postgres-replica]"
    assert (tmp_path / "replica").read_text().strip() == "worker1"
    (tmp_path / "swarm/mam.env").write_text("POSTGRES_REPLICA=off\n")
    assert host(tmp_path)[1] == "[]"


def test_replica_that_became_the_main_database_is_never_removed(tmp_path):
    code, _, out = host(tmp_path, POSTGRES_REPLICA="off", DEPLOYED="1", postgres_replica="principale streaming 0")
    assert code != 0 and "db-switchover" in out
    assert host(tmp_path, POSTGRES_REPLICA="off", DEPLOYED="1", postgres_replica="réplique streaming")[0] == 0


@pytest.mark.parametrize("a,b,ok", [("principale streaming 0", "réplique streaming", True), ("réplique streaming", "principale streaming 0", True),
                                    ("principale", "injoignable", False), ("principale streaming 0", "principale", False)])
def test_db_status(tmp_path, a, b, ok):
    (tmp_path / "replica").write_text("worker1")
    assert (run(tmp_path, "cmd_db_status", postgres=a, postgres_replica=b).returncode == 0) is ok


def test_stack_files():
    base = yaml.safe_load((SWARM / "stack.yml").read_text())
    extra = yaml.safe_load((SWARM / "stack.replica.yml").read_text())
    replica = extra["services"]["postgres-replica"]
    assert replica["deploy"]["placement"]["constraints"] == ["node.labels.mam.replica == true"]
    assert replica["image"] == base["services"]["postgres"]["image"]          # même version des deux côtés
    assert "healthcheck" not in extra["services"]["postgres"]                  # les fusions de piles collent les listes
    assert base["services"]["transcoder"]["environment"]["DB_REPLICA_HOST"] == "${DB_REPLICA_HOST:-}"
    assert "POSTGRES_REPLICA=auto" in (SWARM / "mam.env.example").read_text()


def test_application_is_given_both_databases():
    url = "postgresql+psycopg://mam:x@postgres/mam"
    assert failover_args(url, "") == {}
    assert failover_args("sqlite://", "postgres-replica") == {}
    assert failover_args(url, "postgres-replica") == {"host": "postgres,postgres-replica", "port": "5432,5432", "target_session_attrs": "read-write"}
