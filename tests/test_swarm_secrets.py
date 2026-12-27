"""scripts/swarm.sh secrets --from-env : reprise d'une installation Compose (secrets déjà en partie créés).

Faux « docker » : les secrets Swarm sont des fichiers d'un dossier temporaire (aucun cluster requis).
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DATA = ["postgres_password", "database_url", "s3_access_key", "s3_secret_key", "es_password", "launcher_token",
        "mounter_token", "secret_key"]
MONITORING = ["grafana_admin_password", "es_monitor_password", "pg_monitor_password"]

FAKE_DOCKER = r"""#!/usr/bin/env bash
case "$1 $2" in
  "secret inspect") [ -f "$FAKE_SECRETS/$3" ]; exit ;;
  "volume inspect") [ -n "${FAKE_PGDATA:-}" ]; exit ;;
  "secret create") n=${@: -2:1}; [ -f "$FAKE_SECRETS/$n" ] && exit 1; cat > "$FAKE_SECRETS/$n"; exit 0 ;;
esac
exit 0
"""


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "mam"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts/swarm.sh", root / "scripts/swarm.sh")
    (root / "scripts/lib").mkdir()
    shutil.copy2(REPO / "scripts/lib/diagnose.sh", root / "scripts/lib/diagnose.sh")
    (root / "deploy/swarm").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    secrets = tmp_path / "swarm-secrets"
    secrets.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_SECRETS": str(secrets),
           "MAM_NODE_SECRETS": str(tmp_path / "node-secrets")}
    return root, secrets, env


def run(repo, *args):
    root, _, env = repo
    return subprocess.run(["bash", str(root / "scripts/swarm.sh"), "secrets", *args], cwd=root, env=env,
                          capture_output=True, text=True, timeout=60)


def test_compose_env_without_monitoring_secrets(repo):
    """Cas réel : secrets des données déjà créés, .env Compose sans mots de passe de supervision ni Grafana."""
    root, secrets, _ = repo
    for n in DATA:
        (secrets / f"mam_{n}").write_text("ancien")
    (root / ".env").write_text("POSTGRES_PASSWORD=pg\nES_PASSWORD=es\n")
    r = run(repo, "--from-env", str(root / ".env"))
    assert r.returncode == 0, r.stdout + r.stderr
    for n in MONITORING:
        v = (secrets / f"mam_{n}").read_text()
        assert len(v) == 48 and v not in r.stdout + r.stderr          # aléatoire, jamais affiché
    # Grafana aléatoire : copie lisible par l'administrateur (un secret Swarm ne se relit pas), 0600
    gf = root / "secrets/grafana_admin_password"
    assert gf.read_text() == (secrets / "mam_grafana_admin_password").read_text()
    assert oct(gf.stat().st_mode & 0o777) == "0o600" and oct((root / "secrets").stat().st_mode & 0o777) == "0o700"
    assert "ERREUR" not in r.stdout + r.stderr and "pas une erreur" in r.stdout
    assert all((secrets / f"mam_{n}").read_text() == "ancien" for n in DATA)   # existants intacts


def test_grafana_password_taken_from_compose_secret_file(repo):
    root, secrets, _ = repo
    for n in DATA:
        (secrets / f"mam_{n}").write_text("ancien")
    (root / "secrets").mkdir()
    (root / "secrets/grafana_admin_password").write_text("mdp-grafana-compose")
    (root / ".env").write_text("ES_MONITOR_PASSWORD=esmon\nPG_MONITOR_PASSWORD=pgmon\n")
    r = run(repo, "--from-env", str(root / ".env"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (secrets / "mam_grafana_admin_password").read_text() == "mdp-grafana-compose"
    assert (secrets / "mam_es_monitor_password").read_text() == "esmon"
    assert (secrets / "mam_pg_monitor_password").read_text() == "pgmon"
    assert "mdp-grafana-compose" not in r.stdout + r.stderr


def test_data_secret_missing_from_env_is_never_invented(repo):
    root, secrets, _ = repo
    (root / ".env").write_text("ES_PASSWORD=es\n")
    r = run(repo, "--from-env", str(root / ".env"))
    assert r.returncode != 0 and "POSTGRES_PASSWORD absent de" in r.stderr
    assert not (secrets / "mam_postgres_password").exists()


def test_grafana_password_file_used_without_compose_env(repo):
    """Installation Swarm neuve (sans .env) : mot de passe saisi par install.sh, jamais remplacé par un aléatoire."""
    root, secrets, _ = repo
    (root / "secrets").mkdir()
    (root / "secrets/grafana_admin_password").write_text("saisi-par-install")
    r = run(repo)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (secrets / "mam_grafana_admin_password").read_text() == "saisi-par-install"
    assert len((secrets / "mam_postgres_password").read_text()) == 48


def test_existing_database_without_its_secrets_is_refused(repo):
    """Cluster défait puis réinstallation : des secrets aléatoires rendraient la base illisible, rien n'est créé."""
    root, secrets, env = repo
    env["FAKE_PGDATA"] = "1"
    r = run(repo)
    assert r.returncode != 0 and "start-cluster" in r.stderr and "--from-env" in r.stderr
    assert not list(secrets.iterdir())
    for n in DATA:
        (secrets / f"mam_{n}").write_text("ancien")               # secrets présents : mise à jour ordinaire, acceptée
    assert run(repo).returncode == 0
