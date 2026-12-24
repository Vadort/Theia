"""scripts/upgrade.sh, dans un petit dépôt avec un faux « docker » et de fausses étapes : ordre, garde-fous, retour."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >>"$LOG"
case "$*" in
  "info") exit 0 ;;
  "info --format {{.DockerRootDir}}") echo / ;;
  "service inspect mam_api --format"*) echo "mam-runtime:$(cat "$FAKE/running")" ;;
  "service inspect mam_traefik"|"service inspect mam_api") [ -z "${COMPOSE:-}" ] ;;
  "ps -q"*) echo c1 ;;
  "compose ps"*) echo "${COMPOSE_PS:-api running healthy 0}" ;;
  "image inspect"*) [ -n "${IMAGES_KEPT:-}" ] ;;
  "exec c1 python -c"*) cat "$FAKE/revision" ;;
  "exec c1 alembic downgrade "*) echo "${@: -1}" >"$FAKE/revision" ;;
  "exec c1 python -m mam.cli selftest --help") [ -z "${OLD:-}" ] ;;
  "exec c1 python -m mam.cli selftest") [ -z "${SELFTEST_KO:-}" ] ;;
  *) exit 1 ;;
esac
"""
SWARM = r"""#!/usr/bin/env bash
echo "swarm $*" >>"$LOG"
case "$1" in
  verify) [ -z "${VERIFY_KO:-}" ] ;;
  migrate) cat REVISION >"$FAKE/revision" ;;
  deploy) git rev-parse --short HEAD >"$FAKE/running" ;;
esac
"""


@pytest.fixture
def site(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "FAKE": str(tmp_path), "LOG": str(tmp_path / "log"), "TMPDIR": str(tmp_path),
           "BACKUP_DIR": str(tmp_path / "sauvegardes"), "UPGRADE_MIN_FREE_GB": "0", "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    (tmp_path / "bin").mkdir()
    origin, here = tmp_path / "origin", tmp_path / "theia"

    def script(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)

    def git(where, *a):
        return subprocess.run(["git", "-C", str(where), *a], env=env, check=True, capture_output=True, text=True).stdout.strip()

    script(tmp_path / "bin/docker", DOCKER)
    git(tmp_path, "init", "-q", "-b", "main", str(origin))
    script(origin / "scripts/swarm.sh", SWARM)
    script(origin / "scripts/backup.sh", '#!/bin/sh\necho backup >>"$LOG"\nexit ${BACKUP_KO:-0}\n')
    script(origin / "scripts/install.sh", '#!/bin/sh\necho "install $*" >>"$LOG"\n')
    shutil.copy(REPO / "scripts/upgrade.sh", origin / "scripts/upgrade.sh")
    (origin / "deploy/swarm").mkdir(parents=True)
    (origin / "deploy/swarm/production.env").write_text("MAM_HOST=mam.example.org\n")
    (origin / "REVISION").write_text("0001\n")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "version un")
    git(tmp_path, "clone", "-q", str(origin), str(here))
    old = git(origin, "rev-parse", "--short", "HEAD")
    (origin / "REVISION").write_text("0002\n")
    git(origin, "commit", "-qam", "version deux")
    new = git(origin, "rev-parse", "--short", "HEAD")
    (tmp_path / "running").write_text(old + "\n")
    (tmp_path / "revision").write_text("0001\n")

    def run(*args, **extra):
        (tmp_path / "log").write_text("")
        r = subprocess.run(["bash", str(here / "scripts/upgrade.sh"), *args], env={**env, **extra}, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=60)
        r.log = [x for x in (tmp_path / "log").read_text().splitlines() if x.startswith(("swarm ", "backup", "install ")) or "alembic downgrade" in x or x.endswith("selftest")]
        r.out = r.stdout + r.stderr
        return r
    return type("Site", (), {"run": staticmethod(run), "old": old, "new": new, "here": here, "tmp": tmp_path,
                             "head": staticmethod(lambda: git(here, "rev-parse", "--short", "HEAD")),
                             "branch": staticmethod(lambda: git(here, "branch", "--show-current"))})


VERIFY = "swarm verify https://mam.example.org"
SELFTEST = "docker exec c1 python -m mam.cli selftest"


def test_upgrade_then_rollback_then_upgrade_again(site):
    r = site.run("--yes")
    assert r.returncode == 0, r.out
    assert r.log == [VERIFY, "backup", "swarm build", "swarm secrets", "swarm migrate", "swarm deploy prod", VERIFY, SELFTEST]
    assert "version deux" in r.out and site.head() == site.new
    assert "Déjà à jour" in site.run("--yes").out

    r = site.run("--rollback", "--yes")
    assert r.returncode == 0, r.out
    assert r.log == ["backup", "docker exec c1 alembic downgrade 0001", "swarm build", "swarm secrets", "swarm deploy prod", VERIFY, SELFTEST]
    assert site.head() == site.old and (site.tmp / "revision").read_text() == "0001\n"

    r = site.run("--yes")                                    # repart de la branche suivie avant le retour
    assert r.returncode == 0, r.out
    assert (site.head(), site.branch()) == (site.new, "main")


def test_rollback_reuses_kept_images(site):
    assert site.run("--yes").returncode == 0
    r = site.run("--rollback", "--yes", IMAGES_KEPT="1")
    assert r.returncode == 0 and "swarm build" not in r.log


def test_check_changes_nothing(site):
    r = site.run("--check")
    assert r.returncode == 0 and "version deux" in r.out and r.log == [VERIFY]
    assert site.head() == site.old and not (site.tmp / "sauvegardes").exists()


@pytest.mark.parametrize("extra, message", [({"VERIFY_KO": "1"}, "l'installation actuelle a un problème"), ({"BACKUP_KO": "1"}, "sauvegarde en échec")])
def test_stops_before_any_change(site, extra, message):
    r = site.run("--yes", **extra)
    assert r.returncode != 0 and message in r.out
    assert site.head() == site.old and not any("deploy" in x or "build" in x for x in r.log)


def test_without_terminal_nor_yes_nothing_happens(site):
    r = site.run()
    assert r.returncode != 0 and "--yes" in r.out and r.log == []


def test_modified_files_are_refused(site):
    (site.here / "REVISION").write_text("local\n")
    r = site.run("--yes")
    assert r.returncode != 0 and "fichiers modifiés" in r.out and r.log == []


def test_failed_test_tells_how_to_go_back(site):
    r = site.run("--yes", SELFTEST_KO="1")
    assert r.returncode != 0 and "scripts/upgrade.sh --rollback" in r.out
    assert site.run("--rollback", "--yes").returncode == 0 and site.head() == site.old


def test_test_action_and_older_versions(site):
    r = site.run("--test")
    assert r.returncode == 0 and r.log == [VERIFY, SELFTEST]
    r = site.run("--test", OLD="1")
    assert r.returncode == 0 and "Parcours de test absent" in r.out
    assert site.run("--test", SELFTEST_KO="1").returncode != 0


def test_compose(site):
    r = site.run("--yes", COMPOSE="1")
    assert r.returncode == 0, r.out
    assert r.log == ["backup", "install --yes", SELFTEST]
    assert "Déjà à jour" in site.run("--yes", COMPOSE="1").out
    r = site.run("--test", COMPOSE="1", COMPOSE_PS="api running unhealthy 0")
    assert r.returncode != 0 and "api running unhealthy" in r.out


def test_real_backup_succeeds_without_media_archive_and_keeps_the_latest(tmp_path):
    """Sans archive de médias, la sauvegarde sortait en erreur (code 2) et bloquait la mise à jour."""
    docker = tmp_path / "bin/docker"
    docker.parent.mkdir()
    docker.write_text('#!/bin/sh\ncase "$*" in "ps -q"*) echo c1 ;; *pg_dump*) echo dump ;; *--list*) echo "TABLE DATA public assets" ;; *) cat >/dev/null ;; esac\n')
    docker.chmod(0o755)
    folder = tmp_path / "sauvegardes"
    env = {**os.environ, "BACKUP_DIR": str(folder), "BACKUP_MEDIA_KEEP": "1", "PATH": f"{docker.parent}:{os.environ['PATH']}"}

    def backup():
        return subprocess.run(["bash", str(REPO / "scripts/backup.sh")], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    r = backup()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "terminé" in r.stdout and list(folder.glob("mam-pg-*.dump"))
    for name, age in (("mam-media-1.tar.gz", 200), ("mam-media-2.tar.gz", 100)):
        (folder / name).touch()
        os.utime(folder / name, (1_700_000_000 - age,) * 2)
    assert backup().returncode == 0
    assert [p.name for p in folder.glob("mam-media-*")] == ["mam-media-2.tar.gz"]
