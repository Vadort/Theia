"""scripts/install.sh : prérequis, .env (secrets aléatoires, jamais réécrit), override des ports, idempotence.

Exécuté dans une copie du dépôt avec un faux « docker » (aucun démon requis) ; la configuration Compose produite
est validée par le vrai `docker compose config` quand le binaire est disponible.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
REAL_DOCKER = shutil.which("docker")
FILES = ["scripts/install.sh", "scripts/logs-setup.sh", "docker-compose.yml", "docker-compose.logs.yml",
         "docker-compose.monitoring.yml", ".env.example", "Dockerfile"]

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "info "*|"info") [ "$1" = info ] && { [ "${2:-}" = --format ] && echo /var/lib/docker; exit 0; } ;;
esac
case "$*" in
  "version --format"*) echo 29.1.0 ;;
  "compose version --short") echo 2.40.0 ;;
  "compose config"*) if [ -n "$REAL_DOCKER" ]; then exec "$REAL_DOCKER" "$@"; fi ;;
  "compose ps"*) ;;
  "volume inspect mam_pgdata") [ -n "${FAKE_PGDATA:-}" ] || exit 1 ;;
  *) ;;
esac
exit 0
"""


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "mam"
    for f in FILES:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / f, root / f)
    for d in ("deploy/logs", "deploy/monitoring"):
        shutil.copytree(REPO / d, root / d, ignore=shutil.ignore_patterns("__pycache__"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    return root, bin_dir, sock, tmp_path / "docker.log"


def run(repo, *args, **env_extra):
    root, bin_dir, sock, log = repo
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "MAM_INSTALL_DOCKER_SOCK": str(sock),
           "FAKE_LOG": str(log), "REAL_DOCKER": REAL_DOCKER or "", **env_extra}
    return subprocess.run(["bash", str(root / "scripts/install.sh"), *args], cwd=root, env=env,
                          capture_output=True, text=True, timeout=120)


def env_of(root):
    return dict(line.split("=", 1) for line in (root / ".env").read_text().splitlines()
                if line and not line.startswith("#") and "=" in line)


def test_check_only_changes_nothing(repo):
    r = run(repo, "--check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Aucune modification" in r.stdout
    assert not (repo[0] / ".env").exists() and not (repo[0] / "docker-compose.override.yml").exists()


def test_fresh_install_generates_secrets_and_override(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--api-port", "8080", "--ffmpeg-max", "4")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert oct((root / ".env").stat().st_mode & 0o777) == "0o600"
    assert not any(v.startswith("change-me") for v in env.values()), "secret de démonstration restant"
    secrets = [env[k] for k in ("POSTGRES_PASSWORD", "S3_SECRET_KEY", "ES_PASSWORD", "LAUNCHER_TOKEN", "MOUNTER_TOKEN")]
    assert len(set(secrets)) == len(secrets) and all(len(s) >= 32 for s in secrets), "secrets distincts et longs"
    assert len(env["KIBANA_ENCRYPTION_KEY"]) >= 32
    assert env["DATABASE_URL"] == f"postgresql+psycopg://mam:{env['POSTGRES_PASSWORD']}@postgres:5432/mam"
    assert env["COMPOSE_PROJECT_NAME"] == "mam" and env["MAM_API_PORT"] == "8080" and env["FFMPEG_MAX_CONTAINERS"] == "4"
    assert env["STORAGE_HOST_ROOT"] == str(tmp_path / "st") and (tmp_path / "st").is_dir()
    assert env["MAM_ENV"] == "production" and env["API_DOCS_ENABLED"] == "false" and env["INGEST_BIND"] == "127.0.0.1"
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.override.yml"
    override = (root / "docker-compose.override.yml").read_text()
    assert override.startswith("# Généré par scripts/install.sh") and '"127.0.0.1:9001:9001"' in override
    # Aucun secret dans la sortie du script.
    assert not any(s in r.stdout + r.stderr for s in secrets)


def test_rerun_keeps_env_and_hand_written_override(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0
    before = env_of(root)
    (root / "docker-compose.override.yml").write_text("services:\n  api:\n    ports: !override [\"0.0.0.0:8000:8000\"]\n")
    r = run(repo, "--no-start")
    assert r.returncode == 0, r.stdout + r.stderr
    after = env_of(root)
    assert after == before, "réexécution : .env modifié"
    assert "écrit à la main conservé" in r.stdout
    assert (root / "docker-compose.override.yml").read_text().startswith("services:")


def test_rerun_adds_new_variables_and_keeps_existing_values(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0
    text = (root / ".env").read_text()
    pw = env_of(root)["POSTGRES_PASSWORD"]
    (root / ".env").write_text("\n".join(l for l in text.splitlines() if not l.startswith("PAD_QC_FPS=")) + "\n")
    r = run(repo, "--no-start", "--api-port", "9090")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["PAD_QC_FPS"] == "1" and env["POSTGRES_PASSWORD"] == pw and env["MAM_API_PORT"] == "9090"
    assert "1 variable(s) nouvelle(s)" in r.stdout


def test_existing_database_without_env_is_refused(repo):
    r = run(repo, "--no-start", FAKE_PGDATA="1")
    assert r.returncode != 0 and "mam_pgdata existe mais .env est absent" in r.stderr
    assert not (repo[0] / ".env").exists()


@pytest.mark.parametrize("args, msg", [
    (["--ffmpeg-max", "9"], "1 à 8"), (["--api-port", "70000"], "port"), (["--api-bind", "a;b"], "IPv4"),
    (["--ingest-ports", "9000-9200"], "plage"), (["--storage-root", "rel/path"], "chemin absolu"),
    (["--env", "prod; rm -rf /"], "nom simple"), (["--bogus"], "option inconnue"),
])
def test_invalid_options_refused(repo, args, msg):
    r = run(repo, "--no-start", *args)
    assert r.returncode != 0 and msg in r.stderr
    assert not (repo[0] / ".env").exists()


def test_with_monitoring_implies_logs_and_keeps_consoles_local(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--with-monitoring", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["COMPOSE_FILE"] == ("docker-compose.yml:docker-compose.logs.yml:docker-compose.monitoring.yml:"
                                   "docker-compose.override.yml")
    override = (root / "docker-compose.override.yml").read_text()
    assert '"127.0.0.1:5601:5601"' in override and '"127.0.0.1:3000:3000"' in override


@pytest.mark.skipif(not REAL_DOCKER, reason="binaire docker absent")
def test_generated_configuration_publishes_only_the_api(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--with-monitoring", "--storage-root", str(tmp_path / "st"),
               "--api-port", "8080").returncode == 0
    out = subprocess.run([REAL_DOCKER, "compose", "config", "--format", "json"], cwd=root, capture_output=True,
                         text=True, check=True, env={**os.environ, "COMPOSE_FILE": env_of(root)["COMPOSE_FILE"]}).stdout
    import json
    published = {(s, p.get("host_ip", ""), p.get("published")) for s, svc in json.loads(out)["services"].items()
                 for p in svc.get("ports", [])}
    assert ("api", "0.0.0.0", "8080") in published
    assert all(ip == "127.0.0.1" for s, ip, _ in published if s != "api"), published
