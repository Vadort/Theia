"""scripts/mxl-test-source.sh : source MXL de test (validation des options, identifiants stables, conteneur lancé
sans port ni privilège supplémentaire). Faux Docker : rien n'est lancé. Essai réel : voir docs/ingest.md, « Ingest MXL »."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mxl-test-source.sh"
FAKE = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1 $2" in
  "image inspect") exit 0 ;;
  "inspect -f") [ -f "$FAKE_RUNNING" ] && echo true || exit 1 ;;
  "run -d") touch "$FAKE_RUNNING"; exit 0 ;;
  "compose exec") [ -n "${FAKE_USED:-}" ] && echo "$FAKE_USED" || exit 1; exit 0 ;;
esac
exit 0
"""


@pytest.fixture
def env(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "docker").write_text(FAKE)
    (b / "docker").chmod(0o755 | stat.S_IEXEC)
    return {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "FAKE_LOG": str(tmp_path / "log"),
            "FAKE_RUNNING": str(tmp_path / "running")}, tmp_path


def run(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("args,msg", [(["--root", "rel"], "racine invalide"), (["--domain", "../x"], "--domain"),
                                      (["--size", "1281x720"], "largeur paire"), (["--fps", "120"], "--fps"),
                                      (["--pattern", "x"], "--pattern"), (["--name", "a b"], "--name"),
                                      (["--bogus"], "option inconnue")])
def test_invalid_options(env, args, msg):
    e, tmp = env
    r = run(e, "start", "--root", "/dev/shm/mxl", *args) if args[0] != "--root" else run(e, "start", *args)
    assert r.returncode != 0 and msg in r.stderr


def test_start_runs_writer_without_ports_and_stable_ids(env):
    e, tmp = env
    r = run(e, "start", "--root", "/dev/shm/mxl", "--domain", "test", "--size", "1280x720", "--fps", "25", "--duration", "60")
    assert r.returncode == 0, r.stderr
    log = (tmp / "log").read_text()
    runline = next(line for line in log.splitlines() if line.startswith("run -d"))
    opts = runline.split("--entrypoint")[0]                                  # options Docker seulement
    assert "--user 0" in opts and "-v /dev/shm/mxl:/mxl" in opts and " -p " not in opts and "--privileged" not in opts
    assert "--restart no" in runline and "mxlsink" in runline and "timeout -s INT 60" in runline
    assert "domain=/mxl/test" in runline and "domain_def.json" in runline
    ids = [w.split("=")[1] for w in runline.split() if w.startswith("flow-id=")]
    assert len(ids) == 2 and ids[0] != ids[1]
    assert run(e, "start", "--root", "/dev/shm/mxl").returncode != 0          # déjà en cours
    os.remove(tmp / "running")
    r2 = run(e, "start", "--root", "/dev/shm/mxl", "--domain", "test", "--duration", "60")
    last_run = [line for line in (tmp / "log").read_text().splitlines() if line.startswith("run -d")][-1]
    ids2 = [w.split("=")[1] for w in last_run.split() if w.startswith("flow-id=")]
    assert r2.returncode == 0 and ids2 == ids                                  # même nom, même domaine : mêmes flux


def test_start_tells_how_to_record_from_its_domain(env):
    """Les flux de tout domaine sont enregistrables depuis leur domaine : le script indique où les trouver."""
    e, tmp = env
    r = run(e, "start", "--root", "/dev/shm/mxl", "--domain", "test", "--duration", "60")
    assert r.returncode == 0 and "sélecteur « Domaine » → « test »" in r.stdout, r.stdout
    assert "pas enregistrables" not in r.stdout
    assert "fin prévue" in r.stdout


SWARM_FAKE = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
  "ps -q --filter label=com.docker.swarm.service.name=mam_ingest") echo c0ffee ;;
  "inspect -f {{.Config.Image}} c0ffee") echo "mam-media-mxl:abc123-mxlv2" ;;
  *"Destination \\"/mxl\\""*c0ffee) echo /dev/shm/mxl ;;
  "image inspect mam-media-mxl:abc123-mxlv2") exit 0 ;;
  "image inspect "*) exit 1 ;;
  "inspect -f {{.State.Running}} "*) [ -f "$FAKE_RUNNING" ] && echo true || exit 1 ;;
  "run -d "*) touch "$FAKE_RUNNING" ;;
esac
exit 0
"""


def test_swarm_node_uses_ingest_image_and_root_by_default(env):
    e, tmp = env
    (tmp / "bin" / "docker").write_text(SWARM_FAKE)
    r = run(e, "start", "--domain", "test", "--pattern", "ball", "--duration", "120")    # ni .env, ni --root, ni image
    assert r.returncode == 0, r.stderr
    runline = next(line for line in (tmp / "log").read_text().splitlines() if line.startswith("run -d"))
    assert "-v /dev/shm/mxl:/mxl" in runline and "mam-media-mxl:abc123-mxlv2 -c" in runline
    assert "pattern=ball" in runline
    # MAM_MXL_IMAGE l'emporte sur l'image de l'ingest
    (tmp / "log").unlink()
    r = run({**e, "MAM_MXL_IMAGE": "autre:1"}, "start", "--domain", "test")
    assert r.returncode != 0 and "image autre:1 absente" in r.stderr
