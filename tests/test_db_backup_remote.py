"""Sauvegarde de la base vers de vrais serveurs SFTP, FTP, FTPS et S3 (conteneurs jetables), puis récupération pour restaurer."""
import hashlib
import os
import shutil
import socket
import subprocess
import time
import uuid

import fakeredis
import pytest

from mam import dbbackup, dbrestore, secretbox
from mam.models import DbBackup
from tests.test_db_backup import _config, backup_world, tools  # noqa: F401
from tests.test_db_restore import Objects
from tests.test_workflow_media import media_world  # noqa: F401
from tests.test_workflows import world  # noqa: F401

SFTP, FTP = "atmoz/sftp:latest", "delfer/alpine-ftp-server:latest"
MINIO = "cgr.dev/chainguard/minio@sha256:f6243be11aaaa2fe654d260558e2b3fcef50135e78a3abfd0db802b13444f059"


def _docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=120)


@pytest.fixture
def start(tmp_path_factory):
    names = []

    def run(image, port, *options, args=()):
        if not shutil.which("docker") or _docker("image", "inspect", image, check=False).returncode:
            pytest.skip(f"image {image} absente")
        name = f"theia-remote-{uuid.uuid4().hex[:8]}"
        names.append(name)
        _docker("run", "-d", "--name", name, *options, image, *args)
        ip = _docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name).stdout.strip()
        for _ in range(100):
            try:
                with socket.create_connection((ip, port), 1) as s:
                    if port in (21, 22) and not s.recv(4):
                        raise OSError
                return ip
            except OSError:
                time.sleep(0.2)
        pytest.fail("serveur d'essai non démarré : " + _docker("logs", name, check=False).stderr[-500:])
    yield run
    for name in names:
        _docker("rm", "-f", "-v", name, check=False)


def _serve(kind, start, tmp):
    base = {"id": "loin", "name": "Loin", "kind": kind, "username": "theia", "secret": "mot-de-passe", "base_path": "/depot"}
    if kind == "sftp":
        from mam.workflows import transfer
        t = {**base, "host": start(SFTP, 22, args=("theia:mot-de-passe:::depot",))}
        with transfer.connect({**t, "secret": secretbox.encrypt("mot-de-passe")}, trust_any=True) as r:
            return {**t, "host_key": r.host_key}
    if kind in ("ftp", "ftps"):
        options = ["-e", "USERS=theia|mot-de-passe|/home/theia"]
        if kind == "ftps":
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=essai", "-keyout", str(tmp / "k.pem"), "-out", str(tmp / "c.pem")],
                           check=True, capture_output=True)
            options += ["-v", f"{tmp}:/tls:ro,z", "-e", "TLS_CERT=/tls/c.pem", "-e", "TLS_KEY=/tls/k.pem"]
        return {**base, "base_path": "depot", "host": start(FTP, 21, *options), "verify_tls": False}
    ip = start(MINIO, 9000, "-e", "MINIO_ROOT_USER=theia-essai", "-e", "MINIO_ROOT_PASSWORD=mot-de-passe-s3", args=("server", "/data"))
    import boto3
    url = f"http://{ip}:9000"
    boto3.client("s3", endpoint_url=url, aws_access_key_id="theia-essai", aws_secret_access_key="mot-de-passe-s3", region_name="us-east-1").create_bucket(Bucket="copies")
    return {"id": "loin", "name": "Loin", "kind": "s3", "endpoint_url": url, "bucket": "copies", "username": "theia-essai", "secret": "mot-de-passe-s3", "region": "us-east-1", "base_path": "theia"}


def _fetch(worker, tmp, backup_id):
    r, objects = fakeredis.FakeRedis(decode_responses=True), Objects()
    dbrestore.request(r, {"name": "x", "backup_id": str(backup_id), "fetch": True}, uuid.uuid4(), "alice")
    assert dbrestore.Fetcher(r, worker.runner, objects, str(tmp)).poll()
    state = dbrestore.load(r)
    assert state["status"] == "waiting" and state["source"]["fetch"] is False, state["error"]
    return objects.files[state["source"]["key"]]


@pytest.fixture
def real_size(backup_world):
    """Faux pg_dump, mais 3 Mo de contenu binaire : un transfert en mode texte ou tronqué se verrait."""
    script = backup_world[-1] / "pg_dump"
    script.write_text('#!/bin/sh\n{ echo DUMP; head -c 3000000 /dev/urandom; } > "$4"\n')
    return backup_world


@pytest.mark.parametrize("kind", ["sftp", "ftp", "ftps", "s3"])
def test_backup_and_fetch_from_real_server(real_size, start, tmp_path_factory, monkeypatch, kind):
    client, Session, h, tmp, nas, worker, clock, _tools = real_size
    monkeypatch.setenv("MAM_SECRET_KEY", "k" * 40)
    target = _serve(kind, start, tmp_path_factory.mktemp("tls"))
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": [target]})
    assert r.status_code == 200, r.text
    r = client.put("/settings/db-backup", headers=h["alice"], json=_config(nas, destination="target", target_id="loin", storage_id=None, enabled=True))
    assert r.status_code == 200, r.text
    client.post("/settings/db-backup/run", headers=h["alice"])
    assert worker.poll()
    with Session() as s:
        row = s.query(DbBackup).one()
        assert row.status == "done", row.error
        assert row.size == 3000005
        backup_id, sha = row.id, row.sha256
    shown = client.get("/settings/db-backup", headers=h["alice"]).json()["backups"]
    assert [(b["status"], b["path"].startswith("sauvegardes/base/")) for b in shown] == [("done", True)]
    assert hashlib.sha256(_fetch(worker, tmp, backup_id)).hexdigest() == sha
    assert client.delete(f"/settings/db-backup/backups/{backup_id}", headers=h["alice"]).status_code == 200
    worker.poll()
    with Session() as s:
        assert s.query(DbBackup).count() == 0


def test_fetch_from_network_storage(real_size):
    client, Session, h, tmp, nas, worker, clock, _tools = real_size
    assert client.put("/settings/db-backup", headers=h["alice"], json=_config(nas)).status_code == 200
    client.post("/settings/db-backup/run", headers=h["alice"])
    assert worker.poll()
    with Session() as s:
        row = s.query(DbBackup).one()
    assert hashlib.sha256(_fetch(worker, tmp, row.id)).hexdigest() == row.sha256
    assert not [n for n in os.listdir(tmp) if n.startswith(dbbackup.TMP_PREFIX)]
