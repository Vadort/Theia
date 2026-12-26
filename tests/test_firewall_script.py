"""scripts/firewall.sh : saisie des IP, rôle du nœud, règles ufw limitées aux autres nœuds, aucune action sans accord.

Exécuté avec de faux « ufw » et « sudo » qui journalisent leurs appels (aucun pare-feu réel modifié).
"""
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "firewall.sh"
M, W1, W2 = "192.168.1.73", "192.168.1.173", "192.168.1.174"


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ufw.log"
    fakes = {
        "ufw": f'#!/usr/bin/env bash\necho "$*" >> {log}\n[ "$1" = status ] && echo "Status: active"\nexit 0\n',
        "sudo": '#!/usr/bin/env bash\nexec "$@"\n',
    }
    for name, body in fakes.items():
        p = bin_dir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    e = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
    e.pop("MAM_HTTP_PORT", None)
    e["MAM_CLUSTER_SETTINGS"] = str(tmp_path / "absent.env")   # réglages du poste ignorés
    e["MAM_PRODUCTION_ENV"] = str(tmp_path / "absent-prod.env")
    e.pop("GRAFANA_PORT", None)
    return e, log


def run(env, *args, stdin=""):
    return subprocess.run(["bash", str(SCRIPT), *args], input=stdin, env=env[0], capture_output=True, text=True)


def allowed(out):
    return {line.split("ufw ", 1)[1] for line in out.splitlines() if " allow from " in line}


def rule(src, port, proto, comment):
    return f"allow from {src} to any port {port} proto {proto} comment theia-{comment}"


def test_manager_opens_swarm_ports_to_workers_only(env):
    r = run(env, "--manager", M, "--worker", W1, "--worker", W2, "--lan", "192.168.1.0/24", "--node", M, "--dry-run")
    assert r.returncode == 0, r.stderr
    rules = allowed(r.stdout)
    for w in (W1, W2):
        assert {rule(w, 2377, "tcp", "swarm-gestion"), rule(w, 7946, "tcp", "swarm-decouverte"),
                rule(w, 7946, "udp", "swarm-decouverte"), rule(w, 4789, "udp", "swarm-overlay")} <= rules
    assert rule("192.168.1.0/24", 8000, "tcp", "mam-interface") in rules
    assert rule("192.168.1.0/24", 3000, "tcp", "grafana") in rules
    assert not any(" port 22 " in x or "9000:9003" in x or f"from {M} " in x for x in rules)
    assert not any("0.0.0.0" in x or "any to" in x for x in rules)


def test_first_worker_gets_ssh_from_manager_and_srt(env):
    r = run(env, "--manager", M, "--worker", W1, "--worker", W2, "--lan", "192.168.1.0/24", "--node", W1, "--dry-run")
    assert r.returncode == 0, r.stderr
    rules = allowed(r.stdout)
    assert rule(M, 22, "tcp", "ssh-depuis-manager") in rules
    assert rule("192.168.1.0/24", "9000:9003", "udp", "srt-ingest") in rules
    assert rule("192.168.1.0/24", "1935:1938", "tcp", "rtmp-ingest") in rules
    assert rule(W2, 2377, "tcp", "swarm-gestion") in rules and rule(M, 4789, "udp", "swarm-overlay") in rules
    assert not any(f"from {W1} " in x for x in rules)
    assert "premier worker" in r.stdout


def test_second_worker_has_no_srt(env):
    r = run(env, "--manager", M, "--worker", W1, "--worker", W2, "--lan", "192.168.1.0/24", "--node", W2, "--dry-run")
    assert r.returncode == 0, r.stderr
    assert not any("9000:9003" in x or "1935:1938" in x for x in allowed(r.stdout))


def test_newsroom_ports_open_to_the_newsroom_only(env):
    base = ("--manager", M, "--worker", W1, "--worker", W2, "--lan", "192.168.1.0/24", "--dry-run")
    news = ("--newsroom", "192.168.1.50", "--newsroom", "192.168.1.51")
    mos = {rule(f"192.168.1.{n}", "10540:10541", "tcp", "mos-redaction") for n in (50, 51)}
    assert {x for x in allowed(run(env, *base, *news, "--node", W1).stdout) if "10540" in x} == mos
    for node in (M, W2):
        assert "10540:10541" not in run(env, *base, *news, "--node", node).stdout
    r = run(env, *base, "--node", W1)                                          # sans adresse : fermé, et dit
    assert "10540:10541" not in r.stdout and "10540 et 10541 non ouverts" in r.stdout
    r = run(env, *base, "--newsroom", "192.168.1", "--node", W1)
    assert r.returncode != 0 and "rédaction invalide" in r.stderr
    # Questions : une adresse fausse est redemandée.
    r = run(env, "--node", W1, "--dry-run", stdin=f"{M}\n{W1}\n\n\n1.2.3\n192.168.1.50\n\n")
    assert r.returncode == 0, r.stderr
    assert rule("192.168.1.50", "10540:10541", "tcp", "mos-redaction") in allowed(r.stdout) and "Adresse IP invalide : 1.2.3" in r.stderr


def test_interactive_prompts_and_default_subnet(env):
    # manager, worker 1, fin de liste, sous-réseau par défaut (déduit du manager), pas de rédaction
    r = run(env, "--node", W1, "--dry-run", stdin=f"{M}\n{W1}\n\n\n\n")
    assert r.returncode == 0, r.stderr
    rules = allowed(r.stdout)
    assert rule(M, 22, "tcp", "ssh-depuis-manager") in rules
    assert rule("192.168.1.0/24", 8000, "tcp", "mam-interface") in rules


def test_invalid_input_is_asked_again(env):
    r = run(env, "--node", M, "--dry-run", stdin=f"300.1.1.1\n{M}\n\n{W1}\n\n\n")
    assert r.returncode == 0, r.stderr
    assert "Adresse IP invalide : 300.1.1.1" in r.stderr
    assert "Au moins un worker est requis" in r.stderr


def test_apply_requires_confirmation(env):
    base = ("--manager", M, "--worker", W1, "--lan", "192.168.1.0/24", "--node", W1)
    r = run(env, *base, stdin="non\n")
    assert r.returncode == 0 and "Aucune modification" in r.stdout
    assert not env[1].exists()
    r = run(env, *base, stdin="oui\n")
    assert r.returncode == 0, r.stderr
    calls = env[1].read_text().splitlines()
    assert rule(M, 22, "tcp", "ssh-depuis-manager") in calls
    assert not any(c.startswith(("enable", "delete", "reset", "deny")) for c in calls)


def test_custom_ports_from_environment(env):
    e = (dict(env[0], MAM_HTTP_PORT="8080", GRAFANA_PORT="3300"), env[1])
    r = run(e, "--manager", M, "--worker", W1, "--lan", "10.0.0.0/8", "--node", M, "--dry-run")
    rules = allowed(r.stdout)
    assert rule("10.0.0.0/8", 8080, "tcp", "mam-interface") in rules and rule("10.0.0.0/8", 3300, "tcp", "grafana") in rules


@pytest.mark.parametrize("args,msg", [
    (["--manager", "1.2.3", "--worker", W1], "invalide"),
    (["--manager", M, "--worker", M], "à la fois manager et worker"),
    (["--manager", M, "--worker", W1, "--worker", W1], "deux fois"),
    (["--manager", M, "--worker", W1, "--lan", "192.168.1.0/40"], "sous-réseau invalide"),
    (["--manager", M, "--worker", W1, "--lan", "192.168.1.0/24", "--node", "10.9.9.9"], "ni le manager ni un worker"),
    (["--worker", W1], "aucune réponse"),
    (["--bogus"], "option inconnue"),
])
def test_invalid_input_refused(env, args, msg):
    r = run(env, *args, "--dry-run")
    assert r.returncode != 0
    assert msg in r.stderr


def test_https_opens_80_and_443_on_manager_only(env, tmp_path):
    base = ("--manager", M, "--worker", W1, "--lan", "10.0.0.0/24", "--dry-run")
    rules = allowed(run(env, *base, "--node", M, "--https").stdout)
    assert rule("10.0.0.0/24", 80, "tcp", "traefik-http") in rules and rule("10.0.0.0/24", 443, "tcp", "traefik-https") in rules
    assert not any("mam-interface" in r or "grafana" in r for r in rules)
    rules = allowed(run(env, *base, "--node", W1, "--https").stdout)
    assert not any("traefik" in r or "mam-interface" in r for r in rules)
    # Choix de production mémorisé par scripts/install.sh --https : appliqué sans option, --no-https l'emporte.
    settings = tmp_path / "local.override.env"
    settings.write_text("MAM_INSTALL_DEPLOY=prod\n")
    e = (dict(env[0], MAM_CLUSTER_SETTINGS=str(settings)), env[1])
    assert rule("10.0.0.0/24", 443, "tcp", "traefik-https") in allowed(run(e, *base, "--node", M).stdout)
    assert rule("10.0.0.0/24", 8000, "tcp", "mam-interface") in allowed(run(e, *base, "--node", M, "--no-https").stdout)


def test_https_with_ip_access_opens_grafana_port(env, tmp_path):
    prod = tmp_path / "production.env"
    prod.write_text("MAM_HOST=mam.lan\nMAM_HOST_IPS=10.0.0.7\n")
    e = (dict(env[0], MAM_PRODUCTION_ENV=str(prod)), env[1])
    rules = allowed(run(e, "--manager", M, "--worker", W1, "--lan", "10.0.0.0/24", "--node", M, "--https", "--dry-run").stdout)
    assert rule("10.0.0.0/24", 3000, "tcp", "traefik-grafana-ip") in rules
    assert rule("10.0.0.0/24", 8443, "tcp", "traefik-dashboard-ip") in rules
