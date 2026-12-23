"""Restauration de la base (scripts/restore.sh) : un vrai PostgreSQL jetable, isolé du réseau."""
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
IMAGE = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["postgres"]["image"]


def _docker(*args, check=True, stdin=None):
    return subprocess.run(["docker", *args], capture_output=True, check=check, timeout=120, stdin=stdin)


pytestmark = pytest.mark.skipif(not shutil.which("docker") or _docker("image", "inspect", IMAGE, check=False).returncode != 0,
                                reason="Docker ou l'image PostgreSQL absent")


class Base:
    def __init__(self, tmp_path):
        self.project = f"theia-restore-{uuid.uuid4().hex[:8]}"
        self.dir = tmp_path
        _docker("run", "-d", "--name", self.project, "--network", "none", "--label", f"com.docker.swarm.service.name={self.project}_postgres",
                "-e", "POSTGRES_USER=mam", "-e", "POSTGRES_DB=mam", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", IMAGE)
        for _ in range(120):
            if _docker("exec", self.project, "pg_isready", "-h", "127.0.0.1", "-U", "mam", check=False).returncode == 0:
                break
            time.sleep(0.5)
        self.sql("create table alembic_version(version_num text); insert into alembic_version values ('0001');"
                 "create table assets(id int primary key, title text);"
                 "insert into assets select i, md5(i::text) || repeat(md5((i * 7)::text), 20) from generate_series(1, 5000) i")

    def sql(self, query, db="mam"):
        return _docker("exec", self.project, "psql", "-U", "mam", "-d", db, "-XAtqc", query).stdout.decode().strip()

    def dump(self):
        path = self.dir / "theia.dump"
        path.write_bytes(_docker("exec", self.project, "pg_dump", "-Fc", "-U", "mam", "mam").stdout)
        return path

    def run(self, *args):
        r = subprocess.run([str(REPO / "scripts/restore.sh"), *map(str, args)], capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL, env={**os.environ, "COMPOSE_PROJECT": self.project, "BACKUP_DIR": str(self.dir)})
        return r.returncode, r.stdout + r.stderr

    def databases(self):
        return self.sql("select datname from pg_database where not datistemplate order by 1", "postgres").split()


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    b = Base(tmp_path_factory.mktemp("restore"))
    yield b
    _docker("rm", "-f", "-v", b.project, check=False)


def test_restore_replaces_the_database_and_keeps_the_old_one(base):
    dump = base.dump()
    code, out = base.run("--test", dump)
    assert code == 0 and "5000 médias" in out and "essai réussi" in out, out
    assert base.databases() == ["mam", "postgres"]

    # Depuis la sauvegarde : médias perdus, et une table ajoutée qui faisait échouer « pg_restore --clean ».
    base.sql("create table notes(asset int references assets(id)); delete from assets where id > 10; insert into notes values (1)")
    reader = subprocess.Popen(["docker", "exec", base.project, "psql", "-U", "mam", "-d", "mam", "-c", "select pg_sleep(60)"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)       # connexion ouverte : coupée
    code, out = base.run(dump)
    assert code != 0 and "--yes" in out and base.sql("select count(*) from assets") == "10"      # jamais sans accord
    code, out = base.run(dump, "--yes")
    assert code == 0, out
    assert reader.wait(20) != 0
    assert base.sql("select count(*) from assets") == "5000" and base.sql("select to_regclass('notes') is null") == "t"
    old = [d for d in base.databases() if d.startswith("mam_avant_")]
    assert len(old) == 1 and old[0] in out and base.sql("select count(*) from assets", old[0]) == "10"
    assert len(base.databases()) == 3


def test_damaged_or_foreign_file_changes_nothing(base):
    before, count = base.databases(), base.sql("select count(*) from assets")
    raw = bytearray(base.dump().read_bytes())
    bad = base.dir / "bad.dump"
    middle = len(raw) // 2
    raw[middle:middle + 4096] = bytes(4096)
    bad.write_bytes(raw)
    with bad.open("rb") as fh:                              # le sommaire, seul, ne voit rien
        assert _docker("exec", "-i", base.project, "pg_restore", "--list", stdin=fh).returncode == 0
    code, out = base.run(bad, "--yes")
    assert code != 0 and "rien n'a été modifié" in out, out
    base.sql("create database autre", "postgres")
    base.sql("create table x(a int)", "autre")
    other = base.dir / "autre.dump"
    other.write_bytes(_docker("exec", base.project, "pg_dump", "-Fc", "-U", "mam", "autre").stdout)
    base.sql("drop database autre", "postgres")
    code, out = base.run(other, "--yes")
    assert code != 0 and "pas une sauvegarde de Theia" in out, out
    code, out = base.run(base.dir / "absent.dump", "--yes")
    assert code != 0 and "introuvable" in out, out
    assert base.databases() == before and base.sql("select count(*) from assets") == count
