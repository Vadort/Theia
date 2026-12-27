"""scripts/swarm.sh stop-cluster / start-cluster : cluster défait puis recréé, secrets enregistrés avant l'arrêt.

Faux « docker » à état (dossiers temporaires), une machine par dossier : aucun cluster ni SSH réel.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NAMES = ["postgres_password", "database_url", "s3_access_key", "s3_secret_key", "es_password", "launcher_token",
         "mounter_token", "secret_key", "grafana_admin_password", "es_monitor_password", "pg_monitor_password"]
WORKER = "mam@10.0.0.3"

# H : dossier de la machine (manager ou worker) ; F : état commun (secrets du cluster, journal).
FAKE_DOCKER = r"""#!/usr/bin/env bash
F=$FAKE; H=$F/${FAKE_HOST:-manager}; me=$(cat "$H/name")
echo "${FAKE_HOST:-manager}: $*" >> "$F/log"
a="$*"
case "$a" in
  "info --format {{.Swarm.LocalNodeState}} {{.Swarm.ControlAvailable}}")
    if [ -f "$H/swarm" ]; then [ "${FAKE_HOST:-manager}" = manager ] && echo active true || echo active false; else echo inactive false; fi ;;
  "info --format {{.Swarm.LocalNodeState}} {{.Swarm.NodeID}}") [ -f "$H/swarm" ] && echo "active $me" || echo "inactive " ;;
  "info --format {{.Swarm.LocalNodeState}}") [ -f "$H/swarm" ] && echo active || echo inactive ;;
  "info --format {{.Swarm.NodeID}}"|"info --format {{.Name}}") echo "$me" ;;
  "info --format {{.Swarm.NodeAddr}}") cat "$F/addr" ;;
  "node ls --format {{.Hostname}}") for m in manager worker; do [ ! -f "$F/$m/swarm" ] || cat "$F/$m/name"; done; echo -n "${FAKE_EXTRA_NODE:-}" ;;
  "node inspect "*"--format {{json .Spec.Labels}}") tr '\n' ',' < "$F/labels-$3" 2>/dev/null ;;
  "node inspect "*"--format {{.Description.Hostname}}") echo "$3" ;;
  "node inspect self --format"*) echo true ;;
  "node ls --filter node.label=mam.replica=true"*|"node ls --filter node.label=mam.ingest=true"*) echo "" ;;
  "node update --label-add "*) k=${4%=*}; grep -qxF "\"$k\":\"true\"" "$F/labels-$5" 2>/dev/null || echo "\"$k\":\"true\"" >> "$F/labels-$5" ;;
  "node update --label-rm "*) sed -i "/\"$4\"/d" "$F/labels-$5" 2>/dev/null ;;
  "service ls -q") cat "$F/services"; echo -n "${FAKE_OTHER_SERVICE:-}" ;;
  "service ls -q "*) cat "$F/services" ;;
  "service inspect mam_api --format"*) echo "mam-runtime:abc1234@sha256:00" ;;
  "service inspect mam_traefik --format"*) echo "mam_tls_cert mam_tls_key" ;;
  "service inspect "*) grep -qx "$3" "$F/services" ;;
  "secret ls --format {{.ID}}") ls "$F/swarm-secrets" ;;
  "secret inspect "*" --format "*) echo "${FAKE_TLS_KIND:-self-signed}" ;;
  "secret inspect "*) [ -f "$F/swarm-secrets/$3" ] ;;
  "secret create "*) if [ "${@: -1}" = - ]; then cat; else cat "${@: -1}"; fi > "$F/swarm-secrets/${@: -2:1}" ;;
  "ps -q --filter label=com.docker.stack.namespace=mam"*) [ ! -s "$F/services" ] || echo "c-${FAKE_HOST:-manager}" ;;
  "ps -q --filter label=com.docker.compose"*|"ps -aq --filter label="*) [ ! -f "$H/mounter" ] || echo mounter ;;
  "stop -t 30 mounter"|"rm -f mounter") rm -f "$H/mounter" ;;
  "exec c-manager cat /run/secrets/"*) n=${4##*/}; [ "$n" != "${FAKE_ONLY_WORKER:-}" ] && [ "$n" != "${FAKE_UNREADABLE:-}" ] && cat "$F/swarm-secrets/mam_$n" 2>/dev/null ;;
  "exec c-worker cat /run/secrets/"*) n=${4##*/}; [ "$n" = "${FAKE_ONLY_WORKER:-}" ] && cat "$F/swarm-secrets/mam_$n" ;;
  "stack rm mam") : > "$F/services" ;;
  "swarm leave"*) rm "$H/swarm"; [ "${FAKE_HOST:-manager}" = worker ] || rm -f "$F"/swarm-secrets/* "$F"/labels-* ;;
  "swarm init --advertise-addr "*) touch "$H/swarm"; echo "$4" > "$F/addr" ;;
  "swarm join-token -q worker") echo JETON ;;
  "swarm join --token"*) touch "$H/swarm" ;;
  "image inspect mam-runtime:abc1234") exit 0 ;;
  "image inspect "*) exit 1 ;;
esac
"""
FAKE_SSH = r"""#!/usr/bin/env bash
while [ "$1" = -o ]; do shift 2; done
shift; [ -z "${FAKE_SSH_DENIED:-}" ] || exit 255
[[ "$*" =~ echo\ ([A-Za-z0-9+/=]*) ]]; cmd=$(echo "${BASH_REMATCH[1]}" | base64 -d)
case "$cmd" in "timeout 5"*) exit 0 ;; esac
FAKE_HOST=worker exec sh -c "$cmd"
"""


@pytest.fixture
def cluster(tmp_path):
    root, fake, bin_dir = tmp_path / "mam", tmp_path / "fake", tmp_path / "bin"
    shutil.copytree(REPO / "scripts/lib", root / "scripts/lib")
    script = (REPO / "scripts/swarm.sh").read_text()
    # Le déploiement lui-même est couvert ailleurs : ici, seulement avec quoi il est appelé.
    script = script.replace('case "${1:-}" in\n  setup-code)', """cmd_deploy() {
  echo "deploy $* tag=$MAM_TAG" >> "$FAKE/log"; echo mam_api > "$FAKE/services"; }
case "${1:-}" in\n  setup-code)""")
    assert "deploy $* tag" in script
    (root / "scripts/swarm.sh").write_text(script)
    swarm = root / "deploy/swarm"
    swarm.mkdir(parents=True)
    (swarm / "production.env").write_text("MAM_HOST=mam.test\n")
    (swarm / "mam.env").write_text("")
    (swarm / "local.override.env").write_text(f'MAM_WORKERS="{WORKER}"\n')
    for host, name in (("manager", "node.one"), ("worker", "node-two")):
        (fake / host).mkdir(parents=True)
        (fake / host / "name").write_text(name + "\n")
        (fake / host / "swarm").touch()
        (fake / host / "mounter").touch()
    (fake / "swarm-secrets").mkdir()
    for n in NAMES:
        (fake / "swarm-secrets" / f"mam_{n}").write_text(f"s3cr3t+/={n}")
    for n in ("tls_cert", "tls_key"):
        (fake / "swarm-secrets" / f"mam_{n}").write_text(f"-----BEGIN {n}\nligne\n-----END\n")
    (fake / "addr").write_text("10.0.0.7\n")
    (fake / "services").write_text("mam_api\nmam_traefik\nmam_loki\n")
    (fake / "labels-node.one").write_text('"mam.data":"true"\n"mam.app":"true"\n')
    (fake / "labels-node-two").write_text('"mam.media":"true"\n"mam.ingest":"true"\n"mam.replica":"true"\n')
    bin_dir.mkdir()
    for name, text in (("docker", FAKE_DOCKER), ("ssh", FAKE_SSH), ("ip", "#!/bin/sh\necho '2: eth0 inet 10.0.0.7/24 brd'\n")):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MAM_", "SUDO_"))}
    env |= {"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE": str(fake), "MAM_SSH": str(bin_dir / "ssh"),
            "MAM_NODE_SECRETS": str(tmp_path / "node-secrets"), "MAM_CLUSTER_POLL": "0"}

    def run(*args, **extra):
        return subprocess.run(["bash", str(root / "scripts/swarm.sh"), *args], cwd=root, env={**env, **extra},
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    return root, fake, run


def values(fake):
    return {p.name: p.read_text() for p in (fake / "swarm-secrets").iterdir()}


def test_stop_then_start_gives_back_the_same_cluster(cluster):
    root, fake, run = cluster
    before, labels = values(fake), {p.name: sorted(p.read_text().split()) for p in fake.glob("labels-*")}
    r = run("stop-cluster", "--yes", FAKE_ONLY_WORKER="launcher_token")       # un secret lisible sur le worker seulement
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (fake / "manager/swarm").exists() and not (fake / "worker/swarm").exists() and not values(fake)
    assert not (fake / "manager/mounter").exists() and not (fake / "worker/mounter").exists()
    assert "volume" not in (fake / "log").read_text()                                          # données jamais touchées
    saved = root / "secrets/cluster"
    assert oct(saved.stat().st_mode & 0o777) == "0o700" and oct((saved / "secrets.env").stat().st_mode & 0o777) == "0o600"
    assert "s3cr3t" not in r.stdout + r.stderr + (fake / "log").read_text()

    r = run("start-cluster")
    assert r.returncode == 0, r.stdout + r.stderr
    after = values(fake)
    assert {n: after[f"mam_{n}"] for n in NAMES} == {n: before[f"mam_{n}"] for n in NAMES}
    assert {p.name: sorted(p.read_text().split()) for p in fake.glob("labels-*")} == labels
    assert (fake / "worker/swarm").exists()
    assert "deploy prod --no-monitoring tag=abc1234" in (fake / "log").read_text()
    assert "s3cr3t" not in r.stdout + r.stderr


def test_provided_certificate_and_renamed_secret_are_restored(cluster):
    root, fake, run = cluster
    before = values(fake)
    assert run("stop-cluster", "--yes", FAKE_TLS_KIND="provided").returncode == 0
    with (root / "deploy/swarm/production.env").open("a") as f:
        f.write("MAM_SECRET_LAUNCHER_TOKEN=mam_launcher_token_v2\n")
    assert (root / "secrets/cluster/cert.pem").read_text() == before["mam_tls_cert"]
    assert (root / "secrets/cluster/key.pem").read_text() == before["mam_tls_key"]
    # Certificat d'essai illisible par openssl : seule la reprise du secret renommé est suivie jusqu'au bout ici.
    (root / "secrets/cluster/cert.pem").unlink()
    r = run("start-cluster")
    assert r.returncode == 0, r.stdout + r.stderr
    assert values(fake)["mam_launcher_token_v2"] == before["mam_launcher_token"]


@pytest.mark.parametrize("extra, message", [
    ({"FAKE_UNREADABLE": "secret_key"}, "secrets illisibles : secret_key"),
    ({"FAKE_OTHER_SERVICE": "autre\n"}, "d'autres services que Theia"),
    ({"FAKE_EXTRA_NODE": "inconnu\n"}, "absent de MAM_WORKERS"),
    ({"FAKE_SSH_DENIED": "1"}, "injoignable par SSH"),
])
def test_stop_refuses_before_touching_anything(cluster, extra, message):
    _, fake, run = cluster
    before = values(fake)
    r = run("stop-cluster", "--yes", **extra)
    assert r.returncode != 0 and message in r.stderr, r.stdout + r.stderr
    assert values(fake) == before and (fake / "services").read_text() and (fake / "worker/swarm").exists()
    log = (fake / "log").read_text()
    assert "stack rm" not in log and "swarm leave" not in log


def test_stop_needs_confirmation_and_resumes(cluster):
    _, fake, run = cluster
    r = run("stop-cluster")
    assert r.returncode != 0 and "--yes" in r.stderr and (fake / "services").read_text()
    # Pile retirée puis interruption : les secrets enregistrés sont encore ceux du cluster, la relance termine.
    (fake / "services").write_text("")
    assert run("stop-cluster", "--yes").returncode == 0
    assert not (fake / "manager/swarm").exists()


def test_stop_refuses_when_stack_is_down_and_secrets_unknown(cluster):
    _, fake, run = cluster
    (fake / "services").write_text("")
    r = run("stop-cluster", "--yes")
    assert r.returncode != 0 and "ne sont pas enregistrés" in r.stderr and (fake / "manager/swarm").exists()


def test_start_without_saved_secrets_creates_nothing(cluster):
    _, fake, run = cluster
    (fake / "manager/swarm").unlink()
    r = run("start-cluster")
    assert r.returncode != 0 and "secrets/cluster absent" in r.stderr and not (fake / "manager/swarm").exists()
