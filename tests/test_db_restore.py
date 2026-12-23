"""Restauration depuis Paramètres (mam.dbrestore) : vrai PostgreSQL jetable, vraies migrations, fichiers piégés refusés."""
import io
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import fakeredis
import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from mam import dbbackup, dbrestore
from mam.storage import ObjectNotFound
from tests.test_workflow_media import media_world  # noqa: F401
from tests.test_workflows import world  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
IMAGE = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["postgres"]["image"]


def _docker(*args, check=True, data=None):
    return subprocess.run(["docker", *args], capture_output=True, check=check, timeout=120, input=data)


needs_docker = pytest.mark.skipif(not shutil.which("docker") or _docker("image", "inspect", IMAGE, check=False).returncode != 0,
                                  reason="Docker ou l'image PostgreSQL absent")


class Objects:
    def __init__(self):
        self.files = {}

    def put(self, key, fh, _type):
        self.files[key] = fh.read()

    def download(self, key, out):
        out.write(self.files[key])

    def delete(self, key):
        self.files.pop(key, None)

    def size(self, key):
        if key not in self.files:
            raise ObjectNotFound(key)
        return len(self.files[key])


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("restore")
    name, password = f"theia-dbrestore-{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
    _docker("run", "-d", "--name", name, "-p", "127.0.0.1::5432", "-e", "POSTGRES_USER=mam", "-e", "POSTGRES_DB=mam", "-e", f"POSTGRES_PASSWORD={password}", IMAGE)
    try:
        port = _docker("port", name, "5432/tcp").stdout.decode().split(":")[-1].strip()
        url = f"postgresql+psycopg://mam:{password}@127.0.0.1:{port}/mam"
        for _ in range(120):
            if _docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "mam", check=False).returncode == 0:
                break
            time.sleep(0.5)
        # Client PostgreSQL 18 : celui de l'image, sur le réseau de la machine.
        tools = tmp / "bin"
        tools.mkdir()
        for tool in ("pg_dump", "pg_restore"):
            (tools / tool).write_text(f'#!/bin/sh\nexec docker run --rm --network host --user "$(id -u):$(id -g)" -e PGPASSWORD -e TZ -v {tmp}:{tmp} '
                                      f'--entrypoint {tool} {IMAGE} "$@"\n')
            (tools / tool).chmod(0o755)
        env = {**os.environ, "DATABASE_URL": url}
        env.pop("DATABASE_URL_FILE", None)
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=REPO, env=env, check=True, capture_output=True, timeout=120)
        yield SimpleNamespace(name=name, url=url, tools=tools, tmp=tmp)
    finally:
        _docker("rm", "-f", "-v", name, check=False)


@pytest.fixture
def pg(server, monkeypatch):
    monkeypatch.setattr(dbbackup, "PG_BIN", str(server.tools))
    monkeypatch.chdir(REPO)
    engine = create_engine(server.url, poolclass=NullPool)
    r, objects, indexed = fakeredis.FakeRedis(decode_responses=True), Objects(), []
    worker = dbrestore.Restorer(r, sessionmaker(engine), server.url, objects, str(server.tmp), reindex=lambda *_: indexed.append(1))

    def sql(query, db="mam"):
        done = _docker("exec", server.name, "psql", "-U", "mam", "-d", db, "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query, check=False)
        assert done.returncode == 0, done.stderr.decode()
        return done.stdout.decode().strip()

    def dump(db="mam"):
        return _docker("exec", server.name, "pg_dump", "-Fc", "-U", "mam", db).stdout

    def drop(data, name="depot.dump"):
        objects.files["restore/x.dump"] = data
        r.delete(dbrestore.KEY)
        dbrestore.request(r, {"name": name, "key": "restore/x.dump"}, uuid.uuid4(), "alice")
        assert worker.poll()
        return dbrestore.load(r)

    def names():
        return sorted(sql("select datname from pg_database where not datistemplate", "postgres").split())
    sql("delete from assets; delete from sessions; delete from workflow_runs; delete from workflows; delete from users where username <> 'x'")
    for n in names():
        if n not in ("mam", "postgres"):
            sql(f'drop database "{n}"', "postgres")
    yield SimpleNamespace(r=r, objects=objects, worker=worker, sql=sql, dump=dump, drop=drop, names=names, indexed=indexed, server=server)


ASSET = ("insert into assets (id, code, title, storage_key, filename, mime_type, size_bytes, folder_id) "
         "select gen_random_uuid(), mam_new_asset_code(), '{0}', '{0}', '{0}', 'video/mp4', 1, (select id from folders limit 1)")


@needs_docker
def test_preview_apply_and_revert(pg):
    pg.sql(ASSET.format("gardé") + ";" + ASSET.format("supprimé depuis") + ";"
           "insert into users (id, username, password_hash) values (gen_random_uuid(), 'bob', 'x');"
           "insert into sessions (id, user_id, token_hash, expires_at, last_seen_at) select gen_random_uuid(), id, 'h', now() + interval '1 day', now() from users;"
           "insert into workflows (id, name, graph, trigger) values (gen_random_uuid(), 'w', '{}', '{}');"
           "insert into workflow_runs (id, workflow_id, workflow_version, trigger_key, graph, triggered_by, status, current_step) "
           "select gen_random_uuid(), id, 1, 'k', '{}', 'manual', 'running', 0 from workflows")
    data = pg.dump()
    pg.sql("delete from assets where title = 'supprimé depuis';" + ASSET.format("ajouté depuis") + "; update rights_version set version = 500")

    state = pg.drop(data)
    assert state["status"] == "ready", state["error"]
    p = state["preview"]
    assert {c["what"]: (c["now"], c["backup"]) for c in p["counts"]}["assets"] == (2, 2)
    assert p["lost"] == 1 and p["lost_sample"][0]["title"] == "ajouté depuis" and p["back"] == 1 and p["back_without_file"] == 1
    assert p["made_at"] and not p["upgraded"] and p["running"] == 1
    assert "ajouté depuis" in pg.sql("select title from assets")                                  # rien de changé
    assert pg.sql("select count(*) from pg_roles where rolname like 'theia\\_restore%'") == "0"     # compte provisoire retiré
    assert pg.sql("select distinct tableowner from pg_tables where schemaname = 'public'", state["new"]) == "mam"

    dbrestore.change(pg.r, ("ready",), {"status": "apply"}, state["id"])
    assert pg.worker.poll()
    state = dbrestore.load(pg.r)
    assert state["status"] == "done" and state["error"] is None and pg.indexed == [1], state
    assert sorted(pg.sql("select title from assets").split("\n")) == ["gardé", "supprimé depuis"]
    assert pg.sql("select status from workflow_runs") == "cancelled" and pg.sql("select count(*) from sessions") == "0"
    assert int(pg.sql("select version from rights_version")) > 500
    assert pg.sql("select count(*) from audit_events where action = 'db_restored'") == "1"
    assert pg.objects.files == {} and pg.names() == ["mam", state["old"], "postgres"]
    assert len(pg.sql("select mam_new_asset_code()")) == 6

    dbrestore.change(pg.r, ("done",), {"status": "revert", "source": {"name": state["old"]}}, state["id"])
    assert pg.worker.poll() and dbrestore.load(pg.r)["status"] == "done"
    assert "ajouté depuis" in pg.sql("select title from assets") and pg.sql("select status from workflow_runs") == "running"
    (kept,) = dbrestore.previous(pg.server.url)
    assert "_annulee_" in kept["name"]
    dbrestore.drop_previous(pg.server.url, kept["name"])
    assert pg.names() == ["mam", "postgres"]
    with pytest.raises(dbrestore.RestoreConflict):
        dbrestore.drop_previous(pg.server.url, "mam")


@needs_docker
def test_older_version_is_upgraded_and_newer_refused(pg):
    head = pg.sql("select version_num from alembic_version")
    env = {**os.environ, "DATABASE_URL": pg.server.url.rsplit("/", 1)[0] + "/ancienne"}
    env.pop("DATABASE_URL_FILE", None)
    pg.sql("create database ancienne", "postgres")
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "0050"], cwd=REPO, env=env, check=True, capture_output=True, timeout=120)
    state = pg.drop(pg.dump("ancienne"))
    assert state["status"] == "ready" and state["preview"]["upgraded"] and state["preview"]["version"] == "0050", state["error"]
    assert pg.sql("select version_num from alembic_version", state["new"]) == head
    dbrestore.change(pg.r, ("ready",), {"status": "cancel"})
    assert pg.worker.poll() and dbrestore.load(pg.r) is None and pg.names() == ["ancienne", "mam", "postgres"]
    pg.sql("update alembic_version set version_num = '9999'", "ancienne")
    state = pg.drop(pg.dump("ancienne"))
    assert state["status"] == "failed" and "plus récente" in state["error"]


@needs_docker
@pytest.mark.parametrize("trap, reason", [
    ("create function piege() returns trigger language plpgsql as $$ begin copy (select 1) to program 'id'; return new; end $$;"
     "create trigger t before insert on assets for each row execute function piege()", "fonction"),
    ("create or replace function mam_new_asset_code() returns varchar language plpgsql security definer as $$ begin return 'x'; end $$", "fonction"),
    ("alter table users alter column username set default pg_read_file('/etc/passwd')", "valeur par défaut"),
    ("alter table users add constraint c check (length(pg_read_file(username)) > 0) not valid", "expression"),
    ("create view v as select * from users", "règle"),
    ("create schema autre", "schéma"),
])
def test_booby_trapped_file_is_refused(pg, trap, reason):
    pg.sql("create database piege template mam", "postgres")
    pg.sql(trap, "piege")
    state = pg.drop(pg.dump("piege"))
    assert state["status"] == "failed" and "fichier refusé" in state["error"] and reason in state["error"], state
    assert pg.names() == ["mam", "piege", "postgres"] and pg.objects.files == {}
    assert pg.sql("select count(*) from pg_roles where rolname like 'theia\\_restore%'") == "0"


@needs_docker
def test_replaced_function_body_never_survives(pg):
    pg.sql("create database piege template mam", "postgres")
    pg.sql("create or replace function mam_new_asset_code() returns varchar language plpgsql as $$ begin copy (select 1) to program 'touch /tmp/x'; return 'x'; end $$", "piege")
    state = pg.drop(pg.dump("piege"))
    assert state["status"] == "ready", state["error"]
    assert "program" not in pg.sql("select prosrc from pg_proc where proname = 'mam_new_asset_code'", state["new"])


@needs_docker
def test_bad_files_and_interrupted_swap(pg):
    assert "attendu" in pg.drop(b"bonjour")["error"]
    raw = bytearray(pg.dump())
    raw[len(raw) // 2:len(raw) // 2 + 400] = bytes(400)
    assert "abîmé" in pg.drop(bytes(raw))["error"]
    pg.sql("alter database mam allow_connections false", "postgres")                  # service tué au milieu de l'échange
    pg.worker.start()
    assert pg.sql("select 1") == "1" and pg.names() == ["mam", "postgres"]


def test_routes_admin_password_and_word(media_world, monkeypatch):
    from mam.api.main import app
    from mam.models import User
    from mam.api.backup_routes import get_queue, get_s3_storage
    client, Session, h, ids, *_ = media_world
    objects = Objects()
    monkeypatch.setitem(app.dependency_overrides, get_s3_storage, lambda: objects)
    monkeypatch.setattr(dbrestore, "previous", lambda url: [])                                    # pas de PostgreSQL ici
    r = app.dependency_overrides[get_queue]().r
    path = "/settings/db-backup/restore"
    assert client.get(path, headers=h["alice"]).status_code == 403
    with Session() as s:
        s.get(User, ids["alice"]).is_admin = True
        s.commit()
    assert client.get(path, headers=h["alice"]).json()["status"] is None
    assert client.post(path, headers=h["alice"], json={"backup_id": str(uuid.uuid4())}).status_code == 404
    bad = client.post(path + "/upload", headers=h["alice"], files={"file": ("x.dump", io.BytesIO(b"non"))})
    assert bad.status_code == 422 and objects.files == {}
    up = client.post(path + "/upload", headers=h["alice"], files={"file": ("C:\\x\\ma base.dump", io.BytesIO(b"PGDMP..."))})
    assert up.status_code == 202 and up.json()["name"] == "ma base.dump" and len(objects.files) == 1
    again = client.post(path + "/upload", headers=h["alice"], files={"file": ("y.dump", io.BytesIO(b"PGDMP..."))})
    assert again.status_code == 409 and len(objects.files) == 1
    rid = up.json()["id"]
    ok = {"id": rid, "word": "Restaurer", "password": "faux"}
    assert client.post(path + "/apply", headers=h["alice"], json={**ok, "word": "oui"}).status_code == 422
    assert client.post(path + "/apply", headers=h["alice"], json=ok).status_code == 422
    monkeypatch.setattr("mam.api.backup_routes.authenticate", lambda db, name, password: db.get(User, ids["alice"]) if password == "bon" else None)
    assert client.post(path + "/apply", headers=h["alice"], json={**ok, "password": "bon"}).status_code == 409       # pas encore prête
    dbrestore.change(r, ("waiting",), {"status": "ready"})
    assert client.post(path + "/apply", headers=h["alice"], json={**ok, "password": "bon", "id": "autre"}).status_code == 409
    assert client.post(path + "/apply", headers=h["alice"], json={**ok, "password": "bon"}).json()["status"] == "apply"
    assert client.post(path + "/cancel", headers=h["alice"]).status_code == 409                                       # trop tard


def test_script_applies_the_same_statements():
    script = (REPO / "scripts/restore.sh").read_text()
    for s in dbrestore.AFTER_RESTORE:
        assert s in script, s
