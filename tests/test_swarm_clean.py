"""scripts/swarm.sh clean : anciennes images listées puis supprimées, sauf la version en service et la précédente."""
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FAKE = r"""#!/usr/bin/env bash
echo "$*" >> "$LOG"
case "$1 $2" in
  "service ls") [ "${NO_STACK:-}" ] || printf '%s\n' mam-runtime:ccc3333 mam-media:ccc3333@sha256:aa postgres:18-alpine ;;
  "images --format") if [[ "$*" == *reference* ]]; then printf '%s\n' ccc3333 bbb2222 aaa1111 latest
    else printf '%s\n' mam-runtime:ccc3333 mam-runtime:bbb2222 mam-runtime:aaa1111 mam-media-mxl:aaa1111 postgres:18-alpine theia-essai:x mam-runtime:ddd4444; fi ;;
  "ps --format") echo mam-runtime:ddd4444 ;;
esac
"""


def run(tmp_path, *args, **env):
    fake = tmp_path / "docker"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    r = subprocess.run(["bash", str(REPO / "scripts/swarm.sh"), "clean", *args], capture_output=True, text=True, timeout=30,
                       env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path), "LOG": str(tmp_path / "log"), "MAM_WORKERS": " ",
                            "BACKUP_DIR": str(tmp_path), **env})
    return r, (tmp_path / "log").read_text() if (tmp_path / "log").exists() else ""


def test_lists_without_deleting(tmp_path):
    r, log = run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "  mam-runtime:aaa1111" in r.stdout and "  mam-media-mxl:aaa1111" in r.stdout and "2 image(s)" in r.stdout
    assert "rmi" not in log


def test_apply_keeps_running_previous_and_other_images(tmp_path):
    r, log = run(tmp_path, "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    removed = [line.split()[1] for line in log.splitlines() if line.startswith("rmi ")]
    assert removed == ["mam-media-mxl:aaa1111", "mam-runtime:aaa1111"]      # ddd4444 : employée par un conteneur en marche


def test_previous_version_comes_from_the_last_upgrade(tmp_path):
    (tmp_path / "upgrade.state").write_text("previous=aaa1111ffffffffffffffffffffffffffffffff\nrevision=1\n")
    _, log = run(tmp_path, "--apply")
    assert [line.split()[1] for line in log.splitlines() if line.startswith("rmi ")] == ["mam-runtime:bbb2222"]


def test_nothing_removed_when_the_running_version_is_unknown(tmp_path):
    r, log = run(tmp_path, "--apply", NO_STACK="1")
    assert r.returncode == 1 and "rmi" not in log
