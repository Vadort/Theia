"""scripts/swarm.sh : attente du démarrage des services après « docker stack deploy --detach=true ».

Un service global sans nœud éligible (transcoder-extra avec un seul worker : 0/0) ne bloque pas le déploiement ;
un service qui ne démarre pas fait échouer l'attente après le délai, avec son erreur ; un service qui échoue en
boucle pour une cause reconnue (ex. mot de passe de la base) la fait échouer tout de suite, avec la cause et le remède.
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
  "service ps")
    if [ "${LOOP:-}" ]; then printf '%s\n' "t3 Failed 1 second ago : task: non-zero exit (1)" \
        "t2 Failed 9 seconds ago : task: non-zero exit (1)" "t1 Failed 17 seconds ago : task: non-zero exit (1)"
    else echo "t1 Rejected 2 seconds ago : permission denied"; fi ;;
  "service logs")
    [ "${LOOP:-}" ] && echo 'sqlalchemy.exc.OperationalError: connection failed: FATAL:  password authentication failed for user "mam"' ;;
esac
"""


def run(tmp_path, **env):
    fake = tmp_path / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(0o755)
    script = (f". {REPO}/scripts/lib/diagnose.sh; source <(sed -n '/^log()/p; /^die()/p; /^failed_tasks()/,/^}}/p; "
              "/^service_diagnosis()/,/^}/p; /^pending_services()/,/^}/p; /^wait_converged()/,/^}/p' "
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
    assert "mam_ffmpeg-launcher — Rejected 2 seconds ago : permission denied" in r.stdout


def test_crash_loop_with_known_cause_fails_fast_with_remedy(tmp_path):
    r = run(tmp_path, MAM_DEPLOY_TIMEOUT="600", LAUNCHER_FAILS="1", LOOP="1")    # délai long : l'échec est immédiat
    assert r.returncode == 1, r.stdout + r.stderr
    assert "échoue en boucle (3 tâches en échec depuis le déploiement)" in r.stdout
    assert "password authentication failed" in r.stdout
    assert "cause probable : PostgreSQL refuse le mot de passe" in r.stdout and "scripts/pg-password.sh" in r.stdout


def test_failures_from_before_the_deploy_are_ignored(tmp_path):
    r = run(tmp_path, MAM_DEPLOY_TIMEOUT="0", LAUNCHER_FAILS="1", LOOP="1", FAILED_BEFORE="t1 t2 t3")
    assert r.returncode == 1 and "échoue en boucle" not in r.stdout            # fin par le délai, pas en boucle
    assert "cause probable : PostgreSQL refuse le mot de passe" in r.stdout     # diagnostic affiché au délai


FAKE_DOCKER_UPDATES = r"""#!/usr/bin/env bash
case "$1 $2" in
  "stack services") printf '%s\n' mam_api mam_ingest mam_traefik ;;
  "service inspect")
    s=$3; fmt=$5
    case "$fmt" in
      *ContainerSpec.Image*)
        case $s in mam_api) echo "mam-runtime:new" ;; mam_ingest) echo "mam-media-mxl:${INGEST_TAG:-new}" ;;
                   *) echo "traefik:v3@sha256:abc" ;; esac ;;
      *Message*) [ $s = mam_ingest ] && [ "${INGEST_TAG:-}" ] && echo "rollback_completed : rollback completed" ;;
      *) n=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 )); echo $n > "$STATE"
         if [ $s = mam_ingest ] && [ $n -lt 4 ]; then echo updating; else echo completed; fi ;;
    esac ;;
esac
"""


def run_updates(tmp_path, **env):
    fake = tmp_path / "docker"
    fake.write_text(FAKE_DOCKER_UPDATES)
    fake.chmod(0o755)
    script = (f"source <(sed -n '/^log()/p; /^die()/p; /^check_updates()/,/^}}/p' {REPO}/scripts/swarm.sh); "
              "STACK=mam; MAM_TAG=new; check_updates")
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "STATE": str(tmp_path / "n"),
                               "MAM_DEPLOY_POLL": "0", **env})


def test_deploy_waits_for_updates_and_passes_when_all_on_new_tag(tmp_path):
    r = run_updates(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "mise à jour en cours : mam_ingest" in r.stdout and "ERREUR" not in r.stdout   # traefik : image tierce ignorée


def test_service_rolled_back_to_old_image_fails_the_deploy(tmp_path):
    """Production : l'ingest démarré pendant le redémarrage de PostgreSQL a quitté, Swarm est revenu à l'ancienne image
    et le déploiement affichait OK."""
    r = run_updates(tmp_path, INGEST_TAG="old")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "mam_ingest tourne sur mam-media-mxl:old au lieu de new (rollback_completed" in r.stdout
    assert "docker service update --image mam-media-mxl:new mam_ingest" in r.stdout
