"""scripts/swarm.sh : certificat HTTPS de production (Traefik) — auto-signé, renouvelé, certificat fourni contrôlé.

Faux « docker » : un secret Swarm est un fichier (contenu + étiquettes) d'un dossier temporaire ; vrai openssl.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_SECRETS/calls"
case "$1 $2" in
  "secret inspect")
    [ -f "$FAKE_SECRETS/$3" ] || exit 1
    if [ "${4:-}" = --format ]; then
      k=$(sed -n 's/.*Labels "\([^"]*\)".*/\1/p' <<<"$5"); grep -m1 "^$k=" "$FAKE_SECRETS/$3.labels" | cut -d= -f2-
    fi
    exit 0 ;;
  "secret create")
    shift 2; labels=()
    while [ "$1" = --label ]; do labels+=("$2"); shift 2; done
    [ -f "$FAKE_SECRETS/$1" ] && exit 1
    if [ "$2" = - ]; then cat > "$FAKE_SECRETS/$1"; else cp "$2" "$FAKE_SECRETS/$1"; fi; printf '%s\n' "${labels[@]}" > "$FAKE_SECRETS/$1.labels"; exit 0 ;;
esac
exit 0
"""

# Fonctions HTTPS de swarm.sh, chargées seules (sans le reste du script ni Docker réel).
HARNESS = r"""
set -euo pipefail
log() { echo "LOG $*"; }; die() { echo "DIE $*"; exit 1; }
SWARM_DIR=deploy/swarm; TLS_DIR=secrets/tls
source <(sed -n '/^# --- HTTPS (Traefik)/,/^check_backend_network()/p' scripts/swarm.sh | sed '$d')
source <(sed -n '/^valid_ipv4()/,/^images()/p' scripts/swarm.sh | sed '$d')
"""


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "mam"
    (root / "scripts/lib").mkdir(parents=True)
    shutil.copy2(REPO / "scripts/swarm.sh", root / "scripts/swarm.sh")
    shutil.copy2(REPO / "scripts/lib/diagnose.sh", root / "scripts/lib/diagnose.sh")
    (root / "deploy/swarm").mkdir(parents=True)
    (root / "deploy/swarm/mam.env").write_text("")
    (root / "deploy/swarm/production.env").write_text("MAM_HOST=mam.lan\nGRAFANA_HOST=grafana.mam.lan\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    secrets = tmp_path / "swarm-secrets"
    secrets.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_SECRETS": str(secrets)}
    return root, secrets, env


def sh(repo, script, **extra):
    root, _, env = repo
    return subprocess.run(["bash", "-c", HARNESS + script], cwd=root, env={**env, **extra},
                          capture_output=True, text=True, timeout=60)


def override(root):
    f = root / "deploy/swarm/prod.override.env"
    return dict(l.split("=", 1) for l in f.read_text().splitlines() if "=" in l and not l.startswith("#"))


def sans(cert):
    out = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"],
                         capture_output=True, text=True, check=True).stdout
    return {p.strip().removeprefix("DNS:") for p in out.splitlines()[1].split(",")}


def test_tls_self_signed_command(repo):
    root, secrets, env = repo
    r = subprocess.run(["bash", "scripts/swarm.sh", "tls", "--self-signed"], cwd=root, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    tls = root / "secrets/tls"
    assert sans(tls / "cert.pem") == {"mam.lan", "grafana.mam.lan", "traefik.mam.lan"}   # + tableau de bord Traefik
    subprocess.run(["openssl", "verify", "-CAfile", str(tls / "ca.pem"), str(tls / "cert.pem")], check=True,
                   capture_output=True)
    assert oct((tls / "ca.key").stat().st_mode & 0o777) == "0o600"
    assert (secrets / "mam_tls_cert").read_text() == (tls / "fullchain.pem").read_text()
    assert "mam.tls=self-signed" in (secrets / "mam_tls_cert.labels").read_text()
    assert override(root)["MAM_SECRET_TLS_CERT"] == "mam_tls_cert"


def test_deploy_creates_then_keeps_then_renews_self_signed(repo):
    root, secrets, _ = repo
    hosts = "MAM_HOST=mam.lan GRAFANA_HOST=grafana.mam.lan; "
    r = sh(repo, hosts + "ensure_tls")
    assert r.returncode == 0 and "aucun certificat HTTPS" in r.stdout, r.stdout + r.stderr
    ca = (root / "secrets/tls/ca.pem").read_text()
    # Deuxième déploiement : rien à refaire.
    r = sh(repo, hosts + "MAM_SECRET_TLS_CERT=mam_tls_cert MAM_SECRET_TLS_KEY=mam_tls_key; ensure_tls")
    assert "OK certificat HTTPS mam_tls_cert" in r.stdout, r.stdout + r.stderr
    assert sorted(p.name for p in secrets.glob("mam_tls_cert*") if not p.name.endswith(".labels")) == ["mam_tls_cert"]
    # Nom changé : nouveau certificat (nouveau secret, nom retenu), même autorité.
    r = sh(repo, "MAM_HOST=theia.lan GRAFANA_HOST=grafana.mam.lan MAM_SECRET_TLS_CERT=mam_tls_cert "
                 "MAM_SECRET_TLS_KEY=mam_tls_key; ensure_tls")
    assert r.returncode == 0 and "renouvelé : theia.lan absent" in r.stdout, r.stdout + r.stderr
    new = override(root)["MAM_SECRET_TLS_CERT"]
    assert new.startswith("mam_tls_cert_") and (secrets / new).exists()
    assert sans(root / "secrets/tls/cert.pem") == {"theia.lan", "grafana.mam.lan"}
    assert (root / "secrets/tls/ca.pem").read_text() == ca


def test_provided_certificate_is_never_replaced(repo, tmp_path):
    root, secrets, _ = repo
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-keyout", str(key), "-out", str(cert), "-days", "10", "-subj", "/CN=mam.lan",
                    "-addext", "subjectAltName=DNS:mam.lan"], check=True, capture_output=True)
    r = sh(repo, f"tls_store {cert} {key} provided; MAM_HOST=mam.lan GRAFANA_HOST=grafana.mam.lan; ensure_tls")
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "ATTENTION certificat HTTPS mam_tls_cert" in out and "scripts/swarm.sh tls CERT" in out
    assert not list(secrets.glob("mam_tls_cert_*")) and not (root / "secrets/tls/cert.pem").exists()


def test_override_set_replaces_and_appends(repo):
    root, _, _ = repo
    r = sh(repo, "override_set A 1; override_set B 2; override_set A 3")
    assert r.returncode == 0, r.stdout + r.stderr
    assert override(root) == {"A": "3", "B": "2"}


def test_router_rules_and_ip_in_certificate(repo):
    root, _, _ = repo
    r = sh(repo, "MAM_HOST=mam.lan MAM_HOST_IPS=10.0.0.7,192.168.1.2; router_rules; "
                 'echo "$MAM_ROUTER_RULE"; echo "$IP_ROUTER_RULE"; GRAFANA_HOST=g.lan; tls_hosts; echo "${TLS_HOSTS[*]}"; '
                 'tls_self_signed "${TLS_HOSTS[@]}"; cert_hosts secrets/tls/cert.pem')
    assert r.returncode == 0, r.stdout + r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "Host(`mam.lan`) || Host(`10.0.0.7`) || Host(`192.168.1.2`)"
    assert lines[1] == "Host(`10.0.0.7`) || Host(`192.168.1.2`)"
    assert lines[2] == "mam.lan g.lan traefik.mam.lan 10.0.0.7 192.168.1.2"
    assert lines[-1] == "mam.lan,g.lan,traefik.mam.lan,10.0.0.7,192.168.1.2"
    r = sh(repo, "MAM_HOST=mam.lan MAM_HOST_IPS=; router_rules; echo \"$MAM_ROUTER_RULE|$IP_ROUTER_RULE|$TRAEFIK_HOST\"")
    assert r.stdout.strip() == "Host(`mam.lan`)|Host(`ip-access.invalid`)|traefik.mam.lan"
    r = sh(repo, "MAM_HOST=mam.lan TRAEFIK_HOST=proxy.lan; router_rules; echo $TRAEFIK_HOST")
    assert r.stdout.strip() == "proxy.lan"
    r = sh(repo, "MAM_HOST=mam.lan MAM_HOST_IPS=10.0.0.300; router_rules")
    assert "DIE MAM_HOST_IPS" in r.stdout


def enddate_days(cert):
    import datetime
    out = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-enddate"], capture_output=True, text=True,
                         check=True).stdout.strip().split("=", 1)[1]
    end = datetime.datetime.strptime(out, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=datetime.timezone.utc)
    return (end - datetime.datetime.now(datetime.timezone.utc)).days


def test_certificate_lasts_ten_years_but_never_beyond_the_authority(repo):
    root, _, _ = repo
    r = sh(repo, "tls_self_signed mam.lan")
    assert r.returncode == 0, r.stdout + r.stderr
    tls = root / "secrets/tls"
    assert 3640 <= enddate_days(tls / "cert.pem") <= 3650 and enddate_days(tls / "ca.pem") >= 7290   # CA : 20 ans
    r = sh(repo, "MAM_TLS_DAYS=825 tls_self_signed mam.lan")
    assert 820 <= enddate_days(tls / "cert.pem") <= 825
    # Autorité plus courte (2 ans) : certificat plafonné à sa fin.
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-keyout", str(tls / "ca.key"), "-out", str(tls / "ca.pem"), "-days", "730", "-subj", "/CN=ca",
                    "-addext", "basicConstraints=critical,CA:TRUE"], check=True, capture_output=True)
    r = sh(repo, "tls_self_signed mam.lan")
    assert r.returncode == 0 and enddate_days(tls / "cert.pem") <= 728, r.stdout + r.stderr
    assert sh(repo, "MAM_TLS_DAYS=abc tls_self_signed mam.lan").stdout.startswith("DIE MAM_TLS_DAYS")


def test_dashboard_credentials_created_once_then_rotated(repo):
    root, secrets, _ = repo
    r = sh(repo, "ensure_dashboard; ensure_dashboard")
    assert r.returncode == 0, r.stdout + r.stderr
    pw = (root / "secrets/traefik_dashboard_password").read_text()
    assert len(pw) >= 20 and oct((root / "secrets/traefik_dashboard_password").stat().st_mode & 0o777) == "0o600"
    users = (secrets / "mam_traefik_users").read_text()
    assert users.startswith("admin:$apr1$") and pw not in users + r.stdout       # empreinte seulement, jamais affiché
    check = subprocess.run(["openssl", "passwd", "-apr1", "-salt", users.split("$")[2], pw],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert users.strip() == f"admin:{check}"
    assert override(root)["MAM_SECRET_TRAEFIK_USERS"] == "mam_traefik_users"
    r = sh(repo, "MAM_SECRET_TRAEFIK_USERS=mam_traefik_users; new_dashboard_password; dashboard_store _2")
    assert (root / "secrets/traefik_dashboard_password").read_text() != pw
    assert override(root)["MAM_SECRET_TRAEFIK_USERS"] == "mam_traefik_users_2" and (secrets / "mam_traefik_users_2").exists()


def test_dashboard_password_command_user_file_and_keep(repo, tmp_path):
    """swarm.sh dashboard-password : nom mémorisé, mot de passe lu dans un fichier ou conservé (--keep), validé."""
    root, secrets, _ = repo
    f = tmp_path / "pw"
    f.write_text("Mot-De-Passe-Long\nignoré\n")
    r = sh(repo, f"load_env() {{ :; }}; cmd_dashboard_password --user ops --password-file {f}")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (root / "secrets/traefik_dashboard_password").read_text() == "Mot-De-Passe-Long"
    o = override(root)
    assert o["TRAEFIK_DASHBOARD_USER"] == "ops" and o["MAM_SECRET_TRAEFIK_USERS"].startswith("mam_traefik_users_")
    assert (secrets / o["MAM_SECRET_TRAEFIK_USERS"]).read_text().startswith("ops:$apr1$")
    assert "Mot-De-Passe-Long" not in r.stdout + r.stderr
    r = sh(repo, "load_env() { :; }; sleep 1; cmd_dashboard_password --keep")
    assert r.returncode == 0 and (root / "secrets/traefik_dashboard_password").read_text() == "Mot-De-Passe-Long"
    f.write_text("court\n")
    assert sh(repo, f"load_env() {{ :; }}; cmd_dashboard_password --password-file {f}").stdout.startswith("DIE --password-file")
    assert sh(repo, "load_env() { :; }; cmd_dashboard_password --user 'a b'").stdout.startswith("DIE TRAEFIK_DASHBOARD_USER")


def test_certificate_accepted_by_strict_tls_clients(repo):
    """Identifiants de clé présents : Python 3.13+ (VERIFY_X509_STRICT) refuse un certificat sans Authority Key Identifier."""
    import ssl
    root, _, _ = repo
    r = sh(repo, "tls_self_signed mam.lan 10.0.0.9")
    assert r.returncode == 0, r.stdout + r.stderr
    tls = root / "secrets/tls"
    ext = subprocess.run(["openssl", "x509", "-in", str(tls / "cert.pem"), "-noout", "-ext",
                          "authorityKeyIdentifier,subjectKeyIdentifier"], capture_output=True, text=True, check=True).stdout
    assert "Authority Key Identifier" in ext and "Subject Key Identifier" in ext
    ctx = ssl.create_default_context(cafile=str(tls / "ca.pem"))
    ctx.verify_flags |= getattr(ssl, "VERIFY_X509_STRICT", 0)
    ctx.load_verify_locations(cafile=str(tls / "ca.pem"))          # chaîne chargée sans erreur


def test_certificate_covers_the_ingest_address_for_rtmps(repo, tmp_path):
    """Auto-signé : l'adresse donnée aux émetteurs est ajoutée (même autorité) ; certificat fourni : simple note ; valeur douteuse ignorée."""
    root, secrets, _ = repo
    hosts = "MAM_HOST=mam.lan GRAFANA_HOST=grafana.mam.lan MAM_SECRET_TLS_CERT=mam_tls_cert MAM_SECRET_TLS_KEY=mam_tls_key; "
    assert sh(repo, hosts + "ensure_tls").returncode == 0
    ca = (root / "secrets/tls/ca.pem").read_text()
    env = root / "deploy/swarm/mam.env"
    env.write_text("INGEST_PUBLIC_HOST=10.0.0.3\n")
    r = sh(repo, hosts + "ensure_tls")
    assert r.returncode == 0 and "renouvelé : 10.0.0.3 absent" in r.stdout, r.stdout + r.stderr
    assert "IP Address:10.0.0.3" in sans(root / "secrets/tls/cert.pem") and (root / "secrets/tls/ca.pem").read_text() == ca
    env.write_text("INGEST_PUBLIC_HOST=a b,DNS:x\n")
    r = sh(repo, hosts + 'tls_hosts; echo "N=${#TLS_HOSTS[@]}"')
    assert "N=2" in r.stdout, r.stdout + r.stderr
    env.write_text("INGEST_PUBLIC_HOST=10.0.0.3\n")
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", str(key), "-out", str(cert),
                    "-days", "90", "-subj", "/CN=mam.lan", "-addext", "subjectAltName=DNS:mam.lan,DNS:grafana.mam.lan"], check=True, capture_output=True)
    r = sh(repo, f"tls_store {cert} {key} provided _x; MAM_HOST=mam.lan GRAFANA_HOST=grafana.mam.lan; ensure_tls")
    assert r.returncode == 0 and "note : RTMPS" in r.stdout and "ATTENTION" not in r.stdout, r.stdout + r.stderr
