"""scripts/swarm.sh : attente du démarrage des services après « docker stack deploy --detach=true ».

Un service global sans nœud éligible (transcoder-extra avec un seul worker : 0/0) ne bloque pas le déploiement ;
un service qui ne démarre pas fait échouer l'attente après le délai, avec son erreur.
"""
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

FAKE_DOCKER = r"""#!/usr/bin/env bash
case "$1 $2" in
  "stack services")
    n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo $n > "$STATE"
    echo "mam_transcoder-extra 0/0"
    echo "mam_api 2/2 (max 1 per node)"
    if [ "${LAUNCHER_FAILS:-}" ] || [ $n -lt 3 ]; then echo "mam_ffmpeg-launcher 0/1"; else echo "mam_ffmpeg-launcher 1/1"; fi ;;
  "service ps") echo "Rejected 2 seconds ago permission denied" ;;
esac
"""


def run(tmp_path, **env):
    fake = tmp_path / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(0o755)
    script = ("source <(sed -n '/^log()/p; /^die()/p; /^pending_services()/,/^}/p; /^wait_converged()/,/^}/p' "
              f"{REPO}/scripts/swarm.sh); STACK=mam; wait_converged")
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "STATE": str(tmp_path / "n"),
                               "MAM_DEPLOY_POLL": "0", **env})


def test_global_service_without_eligible_node_does_not_block(tmp_path):
    r = run(tmp_path, MAM_DEPLOY_TIMEOUT="20")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK tous les services ont démarré" in r.stdout
    assert "mam_ffmpeg-launcher" in r.stdout and "transcoder-extra" not in r.stdout   # 0/0 : jamais attendu


def test_service_that_never_starts_fails_with_its_error(tmp_path):
    r = run(tmp_path, MAM_DEPLOY_TIMEOUT="0", LAUNCHER_FAILS="1")
    assert r.returncode == 1
    assert "mam_ffmpeg-launcher : Rejected 2 seconds ago permission denied" in r.stdout
