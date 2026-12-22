"""Réplique PostgreSQL et bascule (deploy/postgres/ha.sh) : deux vrais PostgreSQL jetables, sur un réseau Docker à part."""
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
IMAGE = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["postgres"]["image"]


def _docker(*args, check=True, timeout=120):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


def _ready():
    if not shutil.which("docker"):
        return False
    return _docker("image", "inspect", IMAGE, check=False).returncode == 0


pytestmark = pytest.mark.skipif(not _ready(), reason="Docker ou l'image PostgreSQL absent")


class Pair:
    def __init__(self, tmp_path):
        self.id = f"theia-ha-{uuid.uuid4().hex[:8]}"
        (tmp_path / "pw").write_text("mot:de\\passe-é")
        (tmp_path / "pw").chmod(0o644)
        self.pw = tmp_path / "pw"
        _docker("network", "create", self.id)
        for role in ("primary", "replica"):
            self.create(role)

    def name(self, role):
        return f"{self.id}-{role}"

    def create(self, role):
        other = "replica" if role == "primary" else "primary"
        _docker("run", "-d", "--name", self.name(role), "--network", self.id, "--network-alias", role, "--memory", "256m",
                "-e", f"HA_ROLE={role}", "-e", f"HA_PEER={other}", "-e", "POSTGRES_USER=mam", "-e", "POSTGRES_DB=mam",
                "-e", "POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password", "-e", "HA_TICK=1", "-e", "HA_HANG_SECONDS=6",
                "-e", "HA_STALL_SECONDS=8", "-v", f"{self.pw}:/run/secrets/postgres_password:ro",
                "-v", f"{REPO}/deploy/postgres/pg_hba.conf:/etc/theia/pg_hba.conf:ro",
                "-v", f"{REPO}/deploy/postgres/ha.sh:/etc/theia/ha.sh:ro", "-v", f"{self.name(role)}:/var/lib/postgresql",
                "--entrypoint", "bash", IMAGE, "/etc/theia/ha.sh", "postgres", "-c", "shared_buffers=16MB")

    def sql(self, role, query):
        r = _docker("exec", self.name(role), "psql", "-U", "mam", "-d", "mam", "-XAtqc", query, check=False)
        return r.stdout.strip() if r.returncode == 0 else None

    def sh(self, role, command, check=True):
        return _docker("exec", self.name(role), "sh", "-c", command, check=check)

    def cmd(self, role, command):
        return _docker("exec", self.name(role), "bash", "/etc/theia/ha.sh", command, check=False)

    def wait(self, what, probe, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if probe():
                return
            time.sleep(0.5)
        logs = "".join(f"--- {r}\n" + "\n".join((lambda x: x.stdout + x.stderr)(_docker("logs", self.name(r), check=False)).splitlines()[-15:])
                       for r in ("primary", "replica"))
        raise AssertionError(f"délai dépassé : {what}\n{logs}")

    def replicating(self, main):
        self.wait(f"réplication depuis {main}", lambda: self.sql(main, "select count(*) from pg_stat_replication where state='streaming'") == "1")
        self.wait("réplique à jour notée", lambda: self.sh(main, "test -s /var/lib/postgresql/ha/synced", check=False).returncode == 0)

    def close(self):
        for role in ("primary", "replica"):
            _docker("rm", "-f", "-v", self.name(role), check=False)
            _docker("volume", "rm", "-f", self.name(role), check=False)
        _docker("network", "rm", self.id, check=False)


@pytest.fixture
def pair(tmp_path):
    p = Pair(tmp_path)
    try:
        p.wait("première installation", lambda: p.sql("primary", "select 1") == "1")
        p.replicating("primary")
        p.sql("primary", "create table t (n int); insert into t values (1)")
        p.wait("ligne recopiée", lambda: p.sql("replica", "select count(*) from t") == "1")
        yield p
    finally:
        p.close()


def test_broken_primary_fails_over_then_follows(pair):
    """Base principale abîmée : la réplique devient principale, l'ancienne repart comme réplique ; puis bascule de retour."""
    assert pair.cmd("replica", "promote").stdout.startswith("la base principale répond encore")
    # Simple arrêt du processus : redémarrage sur place, aucune bascule.
    pair.sh("primary", "pkill -9 -x postgres")
    pair.wait("redémarrage sur place", lambda: pair.sql("primary", "insert into t values (2) returning 1") == "1")
    assert pair.sql("replica", "select pg_is_in_recovery()") == "t"
    pair.replicating("primary")
    # Données abîmées : PostgreSQL ne redémarre plus.
    begin = time.time()
    pair.sh("primary", "rm -f /var/lib/postgresql/18/docker/global/pg_control; pkill -9 -x postgres")
    pair.wait("bascule", lambda: pair.sql("replica", "insert into t values (3) returning 1") == "1")
    assert time.time() - begin < 45
    pair.wait("ancienne principale en réplique", lambda: pair.sql("primary", "select count(*) from t where n = 3") == "1")
    assert pair.sql("primary", "select pg_is_in_recovery()") == "t"
    assert pair.sql("primary", "insert into t values (9)") is None                # jamais deux bases en écriture
    assert pair.sql("primary", "select string_agg(n::text, ',' order by n) from t") == "1,2,3"
    # Application : mêmes réglages de connexion, la base en écriture est choisie seule.
    hosts = [_docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", pair.name(r)).stdout.strip()
             for r in ("primary", "replica")]
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import URL
    from mam.db import failover_args
    url = URL.create("postgresql+psycopg", "mam", "mot:de\\passe-é", hosts[0], 5432, "mam").render_as_string(hide_password=False)
    engine = create_engine(url, connect_args={"connect_timeout": 5, **failover_args(url, hosts[1])})
    with engine.connect() as conn:
        assert conn.execute(text("select pg_is_in_recovery(), host(inet_server_addr())")).one() == (False, hosts[1])
    engine.dispose()
    # Retour demandé vers le manager : sans perte.
    pair.replicating("replica")
    assert pair.cmd("replica", "switchover").stdout.strip() == "bascule demandée"
    pair.wait("retour", lambda: pair.sql("primary", "insert into t values (4) returning 1") == "1")
    pair.wait("réplique du retour", lambda: pair.sql("replica", "select count(*) from t") == "4")
    assert pair.cmd("primary", "status").stdout.startswith("principale")


def test_lost_machine_manual_promotion_and_return(pair):
    """Machine arrêtée ou en veille : pas de promotion automatique ; promotion manuelle ; l'ancienne revient en réplique."""
    _docker("pause", pair.name("primary"))
    time.sleep(12)
    assert pair.sql("replica", "select pg_is_in_recovery()") == "t"               # veille : rien ne change
    assert pair.cmd("replica", "promote").stdout.strip() == "promue"
    assert pair.sql("replica", "insert into t values (5) returning 1") == "1"
    _docker("unpause", pair.name("primary"))                                      # réveil : s'efface d'elle-même
    pair.wait("ancienne principale en réplique", lambda: pair.sql("primary", "select count(*) from t where n = 5") == "1")
    assert pair.sql("primary", "select pg_is_in_recovery()") == "t"
    assert pair.sh("primary", "ls /var/lib/postgresql/18").stdout.split() == ["docker", "docker.ancienne"]


def test_stopped_replica_does_not_block_and_lost_volumes_are_rebuilt(pair):
    """Worker arrêté : les écritures continuent. Volume perdu (l'un ou l'autre) : base recopiée depuis l'autre."""
    _docker("rm", "-f", pair.name("replica"))
    assert pair.sql("primary", "insert into t values (6) returning 1") == "1"
    _docker("volume", "rm", pair.name("replica"))
    pair.create("replica")
    pair.wait("réplique refaite", lambda: pair.sql("replica", "select count(*) from t") == "2")
    pair.replicating("primary")
    _docker("rm", "-f", pair.name("primary"))
    _docker("volume", "rm", pair.name("primary"))
    pair.create("primary")                                                        # jamais une base vide à la place
    pair.wait("la réplique prend le relais", lambda: pair.sql("replica", "select pg_is_in_recovery()") == "f")
    pair.wait("volume du manager refait", lambda: pair.sql("primary", "select count(*) from t") == "2")


def test_frozen_postgres_is_restarted(pair):
    """PostgreSQL figé (processus vivant, aucune réponse) : relancé ; les données restent."""
    pair.sh("primary", "pkill -STOP -x postgres")
    pair.wait("relance", lambda: pair.sql("primary", "insert into t values (7) returning 1") == "1", timeout=90)
    assert pair.sql("replica", "select pg_is_in_recovery()") == "t"
