"""scripts/install.sh : prérequis, .env (secrets aléatoires, jamais réécrit), override des ports, idempotence.

Exécuté dans une copie du dépôt avec un faux « docker » (aucun démon requis) ; la configuration Compose produite
est validée par le vrai `docker compose config` quand le binaire est disponible.
"""
import os
import pathlib
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
REAL_DOCKER = shutil.which("docker")
INSTALL_LIB = sorted(str(p.relative_to(REPO)) for p in (REPO / "scripts/lib/install").iterdir())
FILES = ["scripts/install.sh", *INSTALL_LIB, "scripts/swarm.sh", "scripts/lib/diagnose.sh", "docker-compose.yml", "docker-compose.logs.yml",
         "docker-compose.monitoring.yml", "docker-compose.mxl.yml", ".env.example", "Dockerfile"]

FAKE_DOCKER = r"""#!/usr/bin/env bash
if [ -n "${FAKE_REMOTE:-}" ]; then echo "worker: docker $*" >> "$FAKE_LOG"; else echo "$*" >> "$FAKE_LOG"; fi
# Deux nœuds (--worker) : réponses du worker (FAKE_REMOTE) et du manager propres au rattachement.
case "${FAKE_REMOTE:+r}:$*" in
  "r:info --format '{{.Swarm.LocalNodeState}} {{.Swarm.NodeID}}'"|"r:info --format {{.Swarm.LocalNodeState}} {{.Swarm.NodeID}}")
    if [ -f "$FAKE_STATE/joined$FAKE_W" ]; then echo "active wid$FAKE_W"; else echo "inactive "; fi; exit 0 ;;
  r:*"{{.Swarm.NodeID}}"*) echo "wid$FAKE_W"; exit 0 ;;
  r:*"{{.Name}}"*) echo "worker$FAKE_W"; exit 0 ;;
  "r:swarm join --token"*) [ "$(cat)" = "" ] || true; touch "$FAKE_STATE/joined$FAKE_W"; exit 0 ;;
  "r:image inspect"*) [ "$(cat "$FAKE_STATE/loads$FAKE_W" 2>/dev/null)" = 3 ] && { echo sha256:local; exit 0; }; exit 1 ;;
  r:load) cat >/dev/null; echo $(( $(cat "$FAKE_STATE/loads$FAKE_W" 2>/dev/null || echo 0) + 1 )) > "$FAKE_STATE/loads$FAKE_W"; exit 0 ;;
  r:*) exit 0 ;;
  ":swarm join-token -q worker") echo SWMTKN-secret-token; exit 0 ;;
  ":info --format {{.Swarm.NodeAddr}}") echo 10.0.0.1; exit 0 ;;
  ":info --format {{.Name}}") echo node1; exit 0 ;;
  ":node inspect wid"*" --format {{.Description.Hostname}}") w=${3#wid}; echo "worker$w"; exit 0 ;;
  ":node inspect self --format {{json .Spec.Labels}}") echo "${FAKE_SELF_LABELS:-{\}}"; exit 0 ;;
  ":node ls --filter node.label=mam.ingest=true --format {{.Hostname}}") echo "${FAKE_INGEST_NODE:-}"; exit 0 ;;
  ":node ls -q --filter node.label="*) [ -n "${FAKE_LABELED:-}" ] && echo id1; exit 0 ;;
  ":image inspect -f {{.Id}} "*) echo sha256:local; exit 0 ;;
  ":save "*) echo IMAGE; exit 0 ;;
esac
case "$*" in
  "secret inspect mam_grafana_admin_password") [ -z "${FAKE_NO_GF_SECRET:-}" ]; exit ;;
  "secret inspect mam_traefik_users"*) [ -z "${FAKE_NO_TF_SECRET:-}" ] || [ -f "$FAKE_STATE/secret-$3" ]; exit ;;
  "secret create "*mam_traefik_users*" -") cat >/dev/null; touch "$FAKE_STATE/secret-${@: -2:1}"; exit 0 ;;
  "ps -q --filter name=mam_grafana --filter status=running") echo "${FAKE_GRAFANA_CID:-}"; exit 0 ;;
  "exec -i "*" grafana cli admin reset-admin-password --password-from-stdin") cat > "$FAKE_STATE/gf-stdin"; exit 0 ;;
  *Runtimes*) if [ -f "$FAKE_STATE/runtime" ]; then echo '{"nvidia":{},"runc":{}}'; else echo '{"runc":{}}'; fi; exit 0 ;;
  *Swarm.LocalNodeState*) echo "${FAKE_SWARM:-inactive false 0}"; exit 0 ;;
  "stack ls"*) [ -n "${FAKE_STACK:-}" ] && echo mam; exit 0 ;;
  "node inspect self"*) echo node1; exit 0 ;;
  "service ps "*) echo "Complete 1 second ago"; exit 0 ;;
  "ps --filter label=com.docker.compose.project=mam --format "*) [ -n "${FAKE_COMPOSE_UP:-}" ] && for x in $FAKE_COMPOSE_UP; do echo "$x"; done; exit 0 ;;
esac
case "$1 $2" in
  "info "*|"info") [ "$1" = info ] && { [ "${2:-}" = --format ] && echo /var/lib/docker; exit 0; } ;;
esac
case "$*" in
  "version --format"*) echo 29.1.0 ;;
  "compose version --short") echo 2.40.0 ;;
  "compose config"*) if [ -n "$REAL_DOCKER" ]; then exec "$REAL_DOCKER" "$@"; fi ;;
  "compose ps"*) ;;
  "volume inspect mam_pgdata") [ -n "${FAKE_PGDATA:-}" ] || exit 1 ;;
  "volume inspect mam_grafanadata") [ -n "${FAKE_GRAFANA:-}" ] || exit 1 ;;
  "image inspect mam-ingest-mxl:latest") [ -f "$FAKE_STATE/mxl-image" ] || exit 1 ;;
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
    for d in ("deploy/logs", "deploy/monitoring", "deploy/postgres", "deploy/swarm"):
        # Réglages propres au poste (non versionnés : workers réels, hôtes) jamais copiés : aucun accès SSH réel.
        shutil.copytree(REPO / d, root / d, ignore=shutil.ignore_patterns(
            "__pycache__", "*.override.env", "production.env", "mam.env"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    # Ports de la machine de test ignorés (ex. 8000 publié par une pile Swarm locale) : aucun port à l'écoute.
    (bin_dir / "ss").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "ss").chmod(0o755)
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    (tmp_path / "pci").mkdir()
    (tmp_path / "state").mkdir()
    return root, bin_dir, sock, tmp_path / "docker.log"


def run(repo, *args, **env_extra):
    root, bin_dir, sock, log = repo
    tmp = bin_dir.parent
    # Indépendant de la machine de test : ni vrai nvidia-smi, ni vrai bus PCI, ni vrai /etc/os-release.
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "MAM_INSTALL_DOCKER_SOCK": str(sock),
           "FAKE_LOG": str(log), "REAL_DOCKER": REAL_DOCKER or "", "FAKE_STATE": str(tmp / "state"),
           "MAM_INSTALL_NVIDIA_SMI": "fake-nvidia-smi", "MAM_INSTALL_NVIDIA_CTK": "fake-nvidia-ctk",
           "MAM_INSTALL_SYSFS_PCI": str(tmp / "pci"), "MAM_INSTALL_OS_RELEASE": str(tmp / "os-release"),
           # MXL activé par défaut : domaine de test (jamais /dev/shm/mxl de la machine), espace disque suffisant.
           "MAM_INSTALL_MXL_DEFAULT": str(tmp / "shm" / "mxl"), "MXL_MIN_FREE_GB": "0", "MAM_DEPLOY_POLL": "0",
           # Swarm + MXL : règle systemd-tmpfiles écrite ici, jamais dans /etc/tmpfiles.d de la machine de test.
           "MAM_TMPFILES_DIR": str(tmp / "tmpfiles.d"),
           # Disques séparés : aucun par défaut (jamais ceux de la machine de test) ; dossier des médias à soi.
           "MAM_INSTALL_DISKS": "", "MAM_INSTALL_MINIO_UID": str(os.getuid()),
           **env_extra}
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
    assert not any(k.startswith(("KIBANA_", "FILEBEAT_")) for k in env), "variables de l'ancienne pile de logs"
    assert env["DATABASE_URL"] == f"postgresql+psycopg://mam:{env['POSTGRES_PASSWORD']}@postgres:5432/mam"
    assert env["COMPOSE_PROJECT_NAME"] == "mam" and env["MAM_API_PORT"] == "8080" and env["FFMPEG_MAX_CONTAINERS"] == "4"
    assert env["STORAGE_HOST_ROOT"] == str(tmp_path / "st") and (tmp_path / "st").is_dir()
    assert env["MAM_ENV"] == "production" and env["INGEST_BIND"] == "127.0.0.1"
    # Par défaut : logs, supervision, Swagger et détection GPU activés (choix mémorisés).
    assert env["API_DOCS_ENABLED"] == "true" and env["FFMPEG_NVENC"] == "auto"
    assert env["COMPOSE_FILE"] == ("docker-compose.yml:docker-compose.logs.yml:docker-compose.monitoring.yml:"
                                   "docker-compose.mxl.yml:docker-compose.override.yml")
    assert (env["MAM_INSTALL_LOGS"], env["MAM_INSTALL_MONITORING"], env["MAM_INSTALL_SWAGGER"],
            env["MAM_INSTALL_GPU"]) == ("1", "1", "1", "auto")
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
    (["--ffmpeg-max", "25"], "1 à 24"), (["--ffmpeg-max", "0"], "1 à 24"), (["--ffmpeg-gpu-max", "11"], "0 à 10"),
    (["--worker", "a@h1", "--worker", "a@h2", "--ffmpeg-max", "49"], "1 à 48"), (["--consoles-bind", "0.0.0.0;x"], "--consoles-bind"), (["--api-port", "70000"], "port"), (["--api-bind", "a;b"], "IPv4"), (["--mos-bind", "a;b"], "IPv4"),
    (["--ingest-ports", "9000-9200"], "plage"), (["--storage-root", "rel/path"], "chemin absolu"),
    (["--env", "prod; rm -rf /"], "nom simple"), (["--bogus"], "option inconnue"),
])
def test_invalid_options_refused(repo, args, msg):
    r = run(repo, "--no-start", *args)
    assert r.returncode != 0 and msg in r.stderr
    assert not (repo[0] / ".env").exists()


def test_with_monitoring_implies_logs_and_keeps_consoles_local(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--no-logs", "--storage-root", str(tmp_path / "st")).returncode == 0
    r = run(repo, "--no-start", "--with-monitoring")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["COMPOSE_FILE"] == ("docker-compose.yml:docker-compose.logs.yml:docker-compose.monitoring.yml:"
                                   "docker-compose.mxl.yml:docker-compose.override.yml")
    override = (root / "docker-compose.override.yml").read_text()
    assert '"${CONSOLES_BIND:-127.0.0.1}:3000:3000"' in override and "5601" not in override and "loki" not in override
    assert env["CONSOLES_BIND"] == "0.0.0.0"


def published_ports(root):
    import json
    out = subprocess.run([REAL_DOCKER, "compose", "config", "--format", "json"], cwd=root, capture_output=True,
                         text=True, check=True, env={**os.environ, "COMPOSE_FILE": env_of(root)["COMPOSE_FILE"]}).stdout
    return {(s, p.get("host_ip", ""), p.get("published")) for s, svc in json.loads(out)["services"].items()
            for p in svc.get("ports", [])}


@pytest.mark.skipif(not REAL_DOCKER, reason="binaire docker absent")
def test_generated_configuration_publishes_api_and_authenticated_consoles_only(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--api-port", "8080").returncode == 0
    published = published_ports(root)
    network = {(s, p) for s, ip, p in published if ip != "127.0.0.1"}
    # Réseau : interface/API et Grafana (authentifié). Le reste (Prometheus, MinIO…) : boucle locale ; Loki non publié.
    assert network == {("api", "8080"), ("grafana", "3000")}, published
    assert not any(s == "loki" for s, _, _ in published), published
    assert all(ip in ("0.0.0.0", "127.0.0.1") for _, ip, _ in published), published


@pytest.mark.skipif(not REAL_DOCKER, reason="binaire docker absent")
def test_consoles_can_stay_local(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--consoles-bind", "127.0.0.1", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert {s for s, ip, _ in published_ports(root) if ip != "127.0.0.1"} == {"api"}
    assert run(repo, "--no-start").returncode == 0 and env_of(root)["CONSOLES_BIND"] == "127.0.0.1"   # mémorisé


# --- Composants activés par défaut, désactivables, choix mémorisés ---------------------------------------

def test_disabled_components_are_remembered_and_can_be_reenabled(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--no-logs", "--no-swagger", "--no-gpu", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.mxl.yml:docker-compose.override.yml"   # --no-logs ⇒ sans supervision
    assert env["API_DOCS_ENABLED"] == "false" and env["FFMPEG_NVENC"] == "off" and env["MAM_INSTALL_GPU"] == "off"
    assert "grafana" not in (root / "docker-compose.override.yml").read_text()
    assert run(repo, "--no-start").returncode == 0
    assert env_of(root) == env, "réexécution sans option : choix précédents conservés"
    assert run(repo, "--no-start", "--with-logs", "--with-swagger", "--with-gpu").returncode == 0
    env = env_of(root)
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.logs.yml:docker-compose.mxl.yml:docker-compose.override.yml"
    assert env["API_DOCS_ENABLED"] == "true" and env["FFMPEG_NVENC"] == "auto"


def test_no_monitoring_keeps_logs(repo, tmp_path):
    assert run(repo, "--no-start", "--no-monitoring", "--storage-root", str(tmp_path / "st")).returncode == 0
    assert env_of(repo[0])["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.logs.yml:docker-compose.mxl.yml:docker-compose.override.yml"


def test_invalid_remembered_choice_refused(repo, tmp_path):
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0
    env_file = repo[0] / ".env"
    env_file.write_text(env_file.read_text().replace("MAM_INSTALL_GPU=auto", "MAM_INSTALL_GPU=$(reboot)"))
    r = run(repo, "--no-start")
    assert r.returncode != 0 and "MAM_INSTALL_GPU invalide" in r.stderr


# --- GPU NVIDIA ---------------------------------------------------------------------------------------------

def tool(bin_dir, name, body):
    f = bin_dir / name
    f.write_text("#!/usr/bin/env bash\n" + body + "\n")
    f.chmod(0o755)


def gpu_env(repo, *, smi="ok", ctk=False, runtime=False, distro="debian", pci=True):
    """Machine simulée : nvidia-smi (ok | error | absent), toolkit, runtime Docker, distribution, carte PCI."""
    root, bin_dir, _, _ = repo
    tmp = bin_dir.parent
    calls = tmp / "sudo.log"
    if smi == "ok":
        tool(bin_dir, "fake-nvidia-smi", 'echo "NVIDIA RTX A2000, 550.120"')
    elif smi == "error":
        tool(bin_dir, "fake-nvidia-smi", 'echo "NVIDIA-SMI has failed because it couldn\'t communicate with the NVIDIA driver"; exit 9')
    ctk_body = 'echo "nvidia-ctk $*" >> "$FAKE_STATE/../sudo.log"; [ "$1 $2" = "runtime configure" ] && touch "$FAKE_STATE/runtime"; exit 0'
    if ctk:
        tool(bin_dir, "fake-nvidia-ctk", ctk_body)
    if runtime:
        (tmp / "state" / "runtime").touch()
    # sudo simulé : journalise ; « apt-get install » installe le faux nvidia-ctk ; n'exécute rien de réel.
    tool(bin_dir, "sudo", f"""echo "sudo $*" >> "{calls}"; cat >/dev/null 2>&1 || true
case "$*" in
  *"install"*nvidia-container-toolkit*|*"pacman -S"*nvidia-container-toolkit*) printf '%s\\n' '#!/usr/bin/env bash' '{ctk_body}' > "{bin_dir}/fake-nvidia-ctk"; chmod +x "{bin_dir}/fake-nvidia-ctk" ;;
  *fake-nvidia-ctk*) shift 0; exec "$@" ;;
esac
exit 0""")
    tool(bin_dir, "curl", f'echo "curl $*" >> "{calls}"; echo "deb https://nvidia.github.io/libnvidia-container/stable/deb/\\$(ARCH) /"')
    (tmp / "os-release").write_text({"debian": 'ID=debian\n', "ubuntu": 'ID=ubuntu\nID_LIKE=debian\n',
                                     "arch": 'ID=cachyos\nID_LIKE=arch\n', "other": 'ID=gentoo\n'}[distro])
    if pci:
        dev = tmp / "pci" / "0000:01:00.0"
        dev.mkdir(exist_ok=True)
        (dev / "vendor").write_text("0x10de\n")
        (dev / "class").write_text("0x030000\n")
    return calls


def sudo_calls(calls):
    return calls.read_text() if calls.exists() else ""


def test_gpu_absent_cpu_mode(repo, tmp_path):
    calls = gpu_env(repo, smi="absent", pci=False)
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "aucun GPU NVIDIA détecté" in r.stdout and "ATTENTION" not in r.stdout.split("GPU NVIDIA")[1].split("[")[0]
    assert "sudo" not in sudo_calls(calls) and env_of(repo[0])["FFMPEG_NVENC"] == "auto"


def test_nvidia_card_without_driver_continues_in_cpu_mode(repo, tmp_path):
    calls = gpu_env(repo, smi="absent", pci=True)
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "nvidia-smi absent (pilote non installé)" in r.stdout and "mode CPU" in r.stdout
    assert "sudo" not in sudo_calls(calls), "le pilote n'est jamais installé par le script"


def test_nvidia_smi_error_continues_in_cpu_mode(repo, tmp_path):
    calls = gpu_env(repo, smi="error")
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "nvidia-smi en erreur" in r.stdout and "communicate with the NVIDIA driver" in r.stdout
    assert "sudo" not in sudo_calls(calls)


def test_gpu_already_configured_changes_nothing(repo, tmp_path):
    calls = gpu_env(repo, ctk=True, runtime=True)
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "NVIDIA RTX A2000 — pilote 550.120" in r.stdout and "déjà configuré dans Docker" in r.stdout
    assert sudo_calls(calls) == "", "idempotent : aucune installation ni redémarrage de Docker"


@pytest.mark.parametrize("distro, installer", [("ubuntu", "apt-get install"), ("arch", "pacman -S --needed")])
def test_gpu_detected_installs_and_configures_toolkit_once(repo, tmp_path, distro, installer):
    calls = gpu_env(repo, distro=distro)
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    log = sudo_calls(calls)
    assert installer in log and "nvidia-container-toolkit" in log
    assert "nvidia-ctk runtime configure --runtime=docker" in log and "systemctl restart docker" in log
    assert "runtime NVIDIA configuré dans Docker" in r.stdout
    calls.unlink()
    r = run(repo, "--no-start", "--yes")
    assert r.returncode == 0 and sudo_calls(calls) == "" and "déjà configuré" in r.stdout


def test_toolkit_installed_but_runtime_not_configured_only_configures(repo, tmp_path):
    calls = gpu_env(repo, ctk=True)
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    log = sudo_calls(calls)
    assert "install" not in log and "runtime configure" in log and "systemctl restart docker" in log


def test_unsupported_distribution_leaves_gpu_config_untouched(repo, tmp_path):
    calls = gpu_env(repo, distro="other")
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "distribution non prise en charge" in r.stdout and "nvidia-ctk runtime configure" in r.stdout  # marche à suivre
    assert sudo_calls(calls) == ""


def test_non_interactive_without_yes_does_not_touch_system(repo, tmp_path):
    calls = gpu_env(repo)
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "non interactive sans --yes : mode CPU" in r.stdout and sudo_calls(calls) == ""


def test_no_gpu_skips_detection(repo, tmp_path):
    calls = gpu_env(repo)
    r = run(repo, "--no-start", "--yes", "--no-gpu", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0 and "--no-gpu" in r.stdout and sudo_calls(calls) == ""
    assert env_of(repo[0])["FFMPEG_NVENC"] == "off" and env_of(repo[0])["FFMPEG_OPENCL"] == "off"
    assert run(repo, "--no-start", "--with-gpu").returncode == 0
    assert env_of(repo[0])["FFMPEG_NVENC"] == "auto" and env_of(repo[0])["FFMPEG_OPENCL"] == "auto"


# --- CPU par conteneur FFmpeg (--ffmpeg-cpus) ---------------------------------------------------------------

@pytest.mark.parametrize("cpus, places, expect", [("6", "4", "1.5"), ("8", "4", "2"), ("2", "4", "1"), ("64", "4", "8"),
                                                   ("12", "8", "1.5")])
def test_ffmpeg_cpus_auto_keeps_every_place(repo, tmp_path, cpus, places, expect):
    """Auto : CPU du serveur ÷ places, par pas de 0,5, entre 1 et 8 — jamais moins de places qu'avant (sauf serveur
    plus petit que le nombre de places, comme avant)."""
    r = run(repo, "--no-start", "--ffmpeg-max", places, "--storage-root", str(tmp_path / "st"), MAM_INSTALL_NPROC=cpus)
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(repo[0])
    assert env["FFMPEG_CONTAINER_CPUS"] == expect and env["MAM_INSTALL_FFMPEG_CPUS"] == "auto"
    assert f"{expect} CPU par conteneur" in r.stdout


def test_ffmpeg_cpus_explicit_is_remembered_and_auto_recomputed(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--ffmpeg-cpus", "3", "--storage-root", str(tmp_path / "st"), MAM_INSTALL_NPROC="6")
    assert r.returncode == 0 and env_of(root)["FFMPEG_CONTAINER_CPUS"] == "3"
    assert "seulement 2 conteneur(s) FFmpeg" in r.stderr + r.stdout          # 6 CPU ÷ 3 < 4 places : signalé
    assert run(repo, "--no-start", MAM_INSTALL_NPROC="6").returncode == 0
    assert env_of(root)["FFMPEG_CONTAINER_CPUS"] == "3", "choix explicite mémorisé"
    assert run(repo, "--no-start", "--ffmpeg-cpus", "auto", MAM_INSTALL_NPROC="6").returncode == 0
    assert env_of(root)["FFMPEG_CONTAINER_CPUS"] == "1.5" and env_of(root)["MAM_INSTALL_FFMPEG_CPUS"] == "auto"


def test_ffmpeg_cpus_upgrades_old_default(repo, tmp_path):
    """Installation existante (FFMPEG_CONTAINER_CPUS=1 venu de .env.example, sans choix mémorisé) : recalculée."""
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), MAM_INSTALL_NPROC="6").returncode == 0
    env_file = root / ".env"
    text = env_file.read_text().replace("FFMPEG_CONTAINER_CPUS=1.5", "FFMPEG_CONTAINER_CPUS=1")
    env_file.write_text("\n".join(l for l in text.splitlines() if not l.startswith("MAM_INSTALL_FFMPEG_CPUS=")) + "\n")
    assert run(repo, "--no-start", MAM_INSTALL_NPROC="6").returncode == 0
    assert env_of(root)["FFMPEG_CONTAINER_CPUS"] == "1.5"


@pytest.mark.parametrize("bad", ["0", "0.3", "17", "1.25", "2;reboot", "abc"])
def test_ffmpeg_cpus_validated(repo, bad):
    r = run(repo, "--no-start", "--ffmpeg-cpus", bad)
    assert r.returncode != 0 and "--ffmpeg-cpus" in r.stderr and not (repo[0] / ".env").exists()


def test_check_reports_gpu_without_changes(repo):
    calls = gpu_env(repo)
    r = run(repo, "--check", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "NVIDIA RTX A2000" in r.stdout and "sera installé" in r.stdout
    assert sudo_calls(calls) == "" and not (repo[0] / ".env").exists()


# --- Administrateur Grafana ---------------------------------------------------------------------------------

PW = 'Mot de passe "solide" \\ $HOME 2026'


WHISPER_QUESTION = "Mémoire d'une transcription"
GPU_QUESTION = "Conteneurs FFmpeg sur GPU par serveur"
BACKUP_QUESTION = "Dossier des sauvegardes locales de la base"


def run_tty(repo, answers, *args, **env_extra):
    """Exécution dans un vrai terminal (pty) : chaque réponse n'est tapée qu'après l'apparition de sa question, comme
    une personne (une saisie anticipée serait renvoyée par le terminal avant que l'écho soit coupé). `answers` :
    liste de (fragment de question, réponse). Sortie complète du terminal (écho compris)."""
    import pty
    import select
    root, bin_dir, sock, log = repo
    tmp = bin_dir.parent
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "MAM_INSTALL_DOCKER_SOCK": str(sock),
           "FAKE_LOG": str(log), "REAL_DOCKER": REAL_DOCKER or "", "FAKE_STATE": str(tmp / "state"),
           "MAM_INSTALL_NVIDIA_SMI": "fake-nvidia-smi", "MAM_INSTALL_NVIDIA_CTK": "fake-nvidia-ctk",
           "MAM_INSTALL_SYSFS_PCI": str(tmp / "pci"), "MAM_INSTALL_OS_RELEASE": str(tmp / "os-release"),
           "MAM_INSTALL_DISKS": "", "MAM_INSTALL_MINIO_UID": str(os.getuid()), **env_extra}
    # Matériel : « garder les valeurs en place » si le test ne prévoit pas la question (tableau : --hardware).
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(root)
        os.execvpe("bash", ["bash", str(root / "scripts/install.sh"), *args], env)
    out, pending, seen = b"", list(answers), 0
    # Avertissement de début : « oui » si le test ne le prévoit pas.
    auto_warning = not any(q.startswith("La configuration est-elle correcte") for q, _ in answers)
    # Espace maximal des médias (MinIO) : proposition acceptée (Entrée) si le test ne la prévoit pas.
    auto_minio = not any(q.startswith("Espace maximal des médias") for q, _ in answers)
    # Swarm : mode de déploiement (local ou production) : choix proposé (Entrée) si le test ne le prévoit pas.
    auto_mode = not any(q.startswith("Choix [1/2]") for q, _ in answers)
    # Groupes de questions du lancement (composants, réseau, production) : « non » (Entrée) si le test ne les prévoit pas.
    auto_groups = [g for g in ("Configuration [1/2/3]", "Modifier les composants ?", "Modifier le réseau et l'environnement ?",
                               "Modifier le nom de Grafana ou le certificat ?", "Modifier la capacité ?",
                               GPU_QUESTION, WHISPER_QUESTION, BACKUP_QUESTION, "Modifier les durées de conservation et les proxys ?",
                               "Modifier les ressources par service (CPU, mémoire) ?")
                   if not any(g.startswith(q) for q, _ in answers)]
    deadline = __import__("time").time() + float(os.environ.get("MAM_TEST_TTY_TIMEOUT", "120"))
    while __import__("time").time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        text = out.decode("utf-8", "replace")
        if auto_warning and "Continuer l'installation ?" in text:
            auto_warning = False
            os.write(fd, b"o\n")
        if auto_minio and "Espace maximal des médias" in text:
            auto_minio = False
            os.write(fd, b"\n")
        if auto_mode and "Choix [1/2]" in text:
            auto_mode = False
            os.write(fd, b"\n")
        for g in [g for g in auto_groups if g in text]:
            auto_groups.remove(g)
            os.write(fd, b"3\n" if g.startswith("Configuration") else b"\n")
        if pending and pending[0][0] in text[seen:]:
            seen = text.index(pending[0][0], seen) + len(pending[0][0])
            os.write(fd, (pending.pop(0)[1] + "\n").encode())
    else:
        # Délai écoulé (question sans réponse prévue) : le script est arrêté, jamais attendu indéfiniment.
        os.kill(pid, __import__("signal").SIGKILL)
    _, status = os.waitpid(pid, 0)
    return subprocess.CompletedProcess(args, os.waitstatus_to_exitcode(status), out.decode("utf-8", "replace"), "")


def secret(root):
    return (root / "secrets/grafana_admin_password").read_text()


def test_grafana_credentials_asked_masked_confirmed(repo, tmp_path):
    root = repo[0]
    keys = [("Nom de l'administrateur Grafana", "chef.prod"), ("Mot de passe de chef.prod", "court"),
            ("Mot de passe de chef.prod", PW), ("Confirmer", "autre chose"),
            ("Mot de passe de chef.prod", PW), ("Confirmer", PW)]
    r = run_tty(repo, keys, "--no-start", "--storage-root", str(tmp_path / "st"))
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert secret(root) == PW
    assert PW not in out and "solide" not in out, "mot de passe affiché"                     # saisie masquée
    assert "12 à 128 caractères" in out and "Les deux saisies diffèrent" in out           # trop court, non confirmé
    env = env_of(root)
    assert env["GRAFANA_ADMIN_USER"] == "chef.prod" and "GRAFANA_ADMIN_PASSWORD" not in env
    assert PW not in (root / ".env").read_text() and PW not in repo[3].read_text()        # ni .env, ni argument docker
    assert oct((root / "secrets").stat().st_mode & 0o777) == "0o700"
    assert oct((root / "secrets/grafana_admin_password").stat().st_mode & 0o777) == "0o644"   # lu par l'uid de Grafana


def test_grafana_password_not_confirmed_aborts(repo, tmp_path):
    keys = [("Nom de l'administrateur Grafana", "")] + [a for i in range(3) for a in (("Mot de passe de admin", PW), ("Confirmer", f"faux {i}"))]
    r = run_tty(repo, keys, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode != 0 and "non confirmé après 3 essais" in r.stdout + r.stderr
    assert not (repo[0] / "secrets/grafana_admin_password").exists()


def test_grafana_without_terminal_gets_random_password(repo, tmp_path):
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    pw = secret(repo[0])
    assert len(pw) == 48 and pw not in r.stdout + r.stderr and env_of(repo[0])["GRAFANA_ADMIN_USER"] == "admin"


def test_grafana_password_file_and_user_option(repo, tmp_path):
    f = tmp_path / "pw"
    f.write_text(PW + "\n")
    r = run(repo, "--no-start", "--grafana-user", "exploitation", "--grafana-password-file", str(f), "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert secret(repo[0]) == PW and env_of(repo[0])["GRAFANA_ADMIN_USER"] == "exploitation"
    assert PW not in r.stdout + r.stderr
    f.write_text("court\n")
    assert run(repo, "--no-start", "--grafana-password-file", str(f), FAKE_GRAFANA="").returncode != 0


@pytest.mark.parametrize("bad", ["a b", "x;rm", "-x", "é", "chéf"])
def test_grafana_user_validated(repo, bad):
    r = run(repo, "--no-start", "--grafana-user", bad, LC_ALL="fr_FR.UTF-8", LANG="fr_FR.UTF-8")
    assert r.returncode != 0 and "--grafana-user" in r.stderr


def test_existing_install_migrates_password_out_of_env_without_changing_it(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0
    (root / "secrets/grafana_admin_password").unlink()
    with (root / ".env").open("a") as f:
        f.write("GRAFANA_ADMIN_PASSWORD=ancien-mot-de-passe-123\n")
    r = run(repo, "--no-start", FAKE_GRAFANA="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert secret(root) == "ancien-mot-de-passe-123" and "GRAFANA_ADMIN_PASSWORD" not in env_of(root)
    assert "identifiants inchangés" in r.stdout and "ancien-mot-de-passe-123" not in r.stdout + r.stderr


def test_existing_grafana_never_reset_without_explicit_request(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0
    before = secret(root)
    f = tmp_path / "pw"
    f.write_text(PW)
    r = run(repo, "--no-start", "--yes", "--grafana-password-file", str(f), FAKE_GRAFANA="1")
    assert r.returncode == 0 and secret(root) == before and "ignorés sans --reset-grafana-credentials" in r.stdout
    r = run(repo, "--no-start", "--yes", "--reset-grafana-credentials", "--grafana-password-file", str(f), FAKE_GRAFANA="1")
    assert r.returncode != 0 and "retirer --no-start" in r.stderr and secret(root) == before
    r = run(repo, "--no-start", "--reset-grafana-credentials", "--grafana-password-file", str(f), FAKE_GRAFANA="1")
    assert r.returncode != 0 and secret(root) == before                 # sans terminal ni --yes : pas de confirmation


def test_existing_grafana_interactive_change_declined(repo, tmp_path):
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0
    before = secret(root)
    r = run_tty(repo, [("modifier le nom ou le mot de passe", "n")], "--no-start", FAKE_GRAFANA="1")
    assert r.returncode == 0, r.stdout
    assert "modifier le nom ou le mot de passe" in r.stdout and secret(root) == before


def _grafana_image():
    if not REAL_DOCKER:
        return None
    img = yaml.safe_load((REPO / "docker-compose.monitoring.yml").read_text())["services"]["grafana"]["image"]
    return img if subprocess.run([REAL_DOCKER, "image", "inspect", img], capture_output=True).returncode == 0 else None


@pytest.mark.skipif(_grafana_image() is None, reason="Docker ou image Grafana absents (pas de téléchargement en test)")
def test_grafana_api_change_with_real_grafana(tmp_path):
    """Fonctions gf_api / json_str du script, contre un vrai Grafana : mot de passe à caractères spéciaux changé, compte
    renommé, nouveaux identifiants acceptés, anciens refusés ; rien en argument de commande."""
    import time
    import uuid
    name = f"mam-gf-test-{uuid.uuid4().hex[:6]}"
    sec = tmp_path / "secrets"
    sec.mkdir()
    (sec / "pw").write_text("ancien-mot-de-passe-1")
    (sec / "pw").chmod(0o644)
    subprocess.run([REAL_DOCKER, "run", "-d", "--rm", "--name", name, "-e", "GF_SECURITY_ADMIN_USER=admin",
                    "-e", "GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/pw", "-v", f"{sec}:/run/secrets:ro",
                    _grafana_image()], check=True, capture_output=True)
    try:
        for _ in range(60):
            if subprocess.run([REAL_DOCKER, "exec", name, "curl", "-sf", "http://localhost:3000/api/health"], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        script = (REPO / "scripts/lib/install/compose-start.sh").read_text()
        funcs = script[script.index("gf_api() {"):script.index("if [ \"$GF_APPLY\" = 1 ]; then")]
        shim = tmp_path / "bin"
        shim.mkdir()
        (shim / "docker").write_text(f'#!/usr/bin/env bash\n# docker compose exec -T grafana CMD… → docker exec -i {name} CMD…\n'
                                     f'echo "$*" >> {tmp_path}/args.log\nshift 4; exec {REAL_DOCKER} exec -i {name} "$@"\n')
        (shim / "docker").chmod(0o755)
        new_pw = 'N0uveau "mot" \\ de passe $x `y`'
        prog = funcs + r"""
set -e
ME=$(gf_api admin "$OLD" GET /api/user); [ "${ME##*$'\n'}" = 200 ]
R=$(gf_api admin "$OLD" PUT /api/admin/users/1/password "{\"password\":$(json_str "$NEW")}"); echo "pw ${R##*$'\n'}"
R=$(gf_api admin "$NEW" PUT /api/users/1 "{\"login\":$(json_str chef),\"name\":$(json_str chef),\"email\":$(json_str admin@localhost)}"); echo "login ${R##*$'\n'}"
R=$(gf_api chef "$NEW" GET /api/user); echo "nouveau ${R##*$'\n'}"
R=$(gf_api admin "$OLD" GET /api/user); echo "ancien ${R##*$'\n'}"
"""
        r = subprocess.run(["bash", "-c", prog], env={**os.environ, "PATH": f"{shim}:{os.environ['PATH']}",
                                                     "OLD": "ancien-mot-de-passe-1", "NEW": new_pw},
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout.split() == ["pw", "200", "login", "200", "nouveau", "200", "ancien", "401"], r.stdout
        args = (tmp_path / "args.log").read_text()
        assert new_pw not in args and "ancien-mot-de-passe-1" not in args                   # jamais en argument
    finally:
        subprocess.run([REAL_DOCKER, "rm", "-f", name], capture_output=True)


# --- Ingest MXL (activé par défaut) --------------------------------------------------------------------------

def test_mxl_enabled_by_default_with_shm_domain_created(repo, tmp_path):
    root = repo[0]
    default = tmp_path / "shm" / "mxl"          # /dev/shm/mxl hors tests (MAM_INSTALL_MXL_DEFAULT)
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["COMPOSE_FILE"].split(":")[-2:] == ["docker-compose.mxl.yml", "docker-compose.override.yml"]
    assert env["MXL_DOMAIN"] == str(default) and env["MAM_INSTALL_MXL"] == ""      # défaut, non figé dans .env
    # Jamais créé par le script (au nom de l'utilisateur, systemd RemoveIPC l'effacerait) : Docker le crée (root).
    assert not default.exists() and "créé par Docker au démarrage" in r.stdout and "20 à 40 min" in r.stdout
    assert run(repo, "--no-start", "--no-mxl").returncode == 0                       # désactivé : mémorisé
    env = env_of(root)
    assert "docker-compose.mxl.yml" not in env["COMPOSE_FILE"] and env["MAM_INSTALL_MXL"] == "off"
    assert run(repo, "--no-start").returncode == 0
    assert "docker-compose.mxl.yml" not in env_of(root)["COMPOSE_FILE"]
    dom = tmp_path / "autre-mxl"
    r = run(repo, "--no-start", "--mxl-domain", str(dom))                            # autre domaine : mémorisé
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["MXL_DOMAIN"] == env["MAM_INSTALL_MXL"] == str(dom) and not dom.exists()
    dom.mkdir()                                                                       # dossier existant
    r = run(repo, "--no-start")
    fs = subprocess.run(["stat", "-f", "-c", "%T", str(dom)], capture_output=True, text=True).stdout.strip()
    assert ("hors d'un tmpfs" in r.stdout) == (fs != "tmpfs")                         # pas en mémoire : averti
    assert run(repo, "--no-start").returncode == 0 and env_of(root)["MXL_DOMAIN"] == str(dom)


def test_mxl_skipped_without_disk_space_not_remembered(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), MXL_MIN_FREE_GB="100000")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert "docker-compose.mxl.yml" not in env["COMPOSE_FILE"] and env["MAM_INSTALL_MXL"] == ""   # non mémorisé
    assert "MXL non activé pour cette exécution" in r.stdout and "100000 Go nécessaires" in r.stdout
    assert run(repo, "--no-start").returncode == 0                                    # espace libéré : activé
    assert "docker-compose.mxl.yml" in env_of(root)["COMPOSE_FILE"]
    (tmp_path / "state" / "mxl-image").write_text("")                                 # image déjà construite
    r = run(repo, "--no-start", MXL_MIN_FREE_GB="100000")
    assert r.returncode == 0 and "docker-compose.mxl.yml" in env_of(root)["COMPOSE_FILE"]
    assert "MXL non activé" not in r.stdout


@pytest.mark.parametrize("bad", ["relatif/mxl", "/dev/shm/mxl;rm", "/a b"])
def test_mxl_domain_validated(repo, bad):
    r = run(repo, "--no-start", "--mxl-domain", bad)
    assert r.returncode != 0 and "--mxl-domain" in r.stderr


@pytest.mark.skipif(not REAL_DOCKER, reason="binaire docker absent")
def test_mxl_overlay_renders(repo, tmp_path):
    root = repo[0]
    dom = tmp_path / "mxl"
    dom.mkdir()
    assert run(repo, "--no-start", "--mxl-domain", str(dom), "--storage-root", str(tmp_path / "st")).returncode == 0
    import json
    out = subprocess.run([REAL_DOCKER, "compose", "config", "--format", "json"], cwd=root, capture_output=True, text=True,
                         env={**os.environ, "COMPOSE_FILE": env_of(root)["COMPOSE_FILE"]})
    assert out.returncode == 0, out.stderr
    svc = json.loads(out.stdout)["services"]
    assert svc["ingest"]["build"]["target"] == "media-mxl" and svc["ingest"]["environment"]["MXL_DOMAINS"] == "/mxl"
    for name in ("api", "ingest"):     # monté sur /mxl (pas sous /dev/shm, masqué dans un conteneur), lecture seule
        mount = next(v for v in svc[name]["volumes"] if v.get("target") == "/mxl")
        assert mount["source"] == str(dom) and mount["read_only"] is True, name
    assert "ports" not in {k for k in svc["ingest"] if k == "ports" and str(dom) in str(svc["ingest"]["ports"])}


def test_mxl_domain_owned_by_user_in_dev_shm_warned(repo, tmp_path):
    """Sous /dev/shm, un domaine appartenant à un utilisateur ordinaire est effacé par systemd (RemoveIPC) à la fin
    de sa dernière session : averti, avec la correction (constaté en production)."""
    import uuid as _uuid
    if os.getuid() < 1000 or not os.path.isdir("/dev/shm"):
        pytest.skip("test à lancer par un utilisateur ordinaire, avec /dev/shm")
    dom = f"/dev/shm/mam-test-{_uuid.uuid4().hex[:8]}"
    os.mkdir(dom)
    try:
        r = run(repo, "--no-start", "--mxl-domain", dom, "--storage-root", str(tmp_path / "st"))
        assert r.returncode == 0, r.stdout + r.stderr
        assert "RemoveIPC" in r.stdout and f"sudo chown root: {dom}" in r.stdout
    finally:
        os.rmdir(dom)


# --- Capacité : profil et options (processus de l'API, conteneurs FFmpeg, mémoire des services) -------------------

def test_default_capacity_unchanged(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert (env["API_WORKERS"], env["API_MEMORY"], env["FFMPEG_MAX_CONTAINERS"]) == ("2", "1g", "4")
    assert (env["POSTGRES_MEMORY"], env["MINIO_MEMORY"], env["REDIS_MEMORY"]) == ("512m", "1638m", "384m")
    assert "POSTGRES_SHARED_BUFFERS" not in env                       # PostgreSQL : ses valeurs par défaut
    assert "capacité : API 2 processus, FFmpeg ≤ 4" in r.stdout or "limites mémoire cumulées" in r.stdout


def test_es_memory_leaves_room_for_off_heap(repo, tmp_path):
    """Tas de 512m : Elasticsearch occupe ~1,14 Gio résidents sur le serveur (2026-12-09) ; l'ancienne règle
    (tas + 512m = 1 Gio) l'aurait fait tuer. Limite = max(2 × tas, tas + 1536m)."""
    root = repo[0]
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--es-heap", "512m").returncode == 0
    env = env_of(root)
    assert env["ES_JAVA_OPTS"] == "-Xms512m -Xmx512m" and env["ES_MEMORY"] == "2048m"


def test_station_profile_and_explicit_options_win(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--profile", "station", "--minio-memory", "3g")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert (env["API_WORKERS"], env["API_MEMORY"], env["FFMPEG_MAX_CONTAINERS"]) == ("4", "2g", "5")
    assert env["ES_JAVA_OPTS"] == "-Xms1024m -Xmx1024m" and env["ES_MEMORY"] == "2560m"
    assert (env["POSTGRES_MEMORY"], env["POSTGRES_SHARED_BUFFERS"], env["POSTGRES_EFFECTIVE_CACHE_SIZE"]) == ("1024m", "256MB", "768MB")
    assert env["MINIO_MEMORY"] == "3g"                                   # l'option l'emporte sur le profil
    # nouvelle exécution sans option : réglages conservés
    assert run(repo, "--no-start").returncode == 0
    again = env_of(root)
    assert all(again[k] == env[k] for k in ("API_WORKERS", "API_MEMORY", "FFMPEG_MAX_CONTAINERS", "ES_JAVA_OPTS", "POSTGRES_MEMORY", "MINIO_MEMORY"))


def test_api_workers_alone_scales_api_memory(repo, tmp_path):
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--api-workers", "6")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(repo[0])
    assert env["API_WORKERS"] == "6" and env["API_MEMORY"] == "3072m"   # 512 Mo par processus


@pytest.mark.parametrize("args,why", [(["--profile", "z800"], "standard, station ou auto"), (["--api-workers", "0"], "1 à 16"),
                                      (["--es-heap", "64g"], "--es-heap"), (["--pg-memory", "4 Go"], "taille attendue"),
                                      (["--minio-memory", "100m"], "--minio-memory")])
def test_capacity_options_validated(repo, tmp_path, args, why):
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), *args)
    assert r.returncode != 0 and why in (r.stdout + r.stderr) and not (repo[0] / ".env").exists()


def test_memory_overcommit_warned(repo, tmp_path):
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--es-heap", "31g", "--pg-memory", "128g", "--minio-memory", "64g", "--api-memory", "64g")
    assert r.returncode == 0 and "limites mémoire cumulées" in r.stdout and "réduisez" in r.stdout


# --- Matériel des serveurs et configuration conseillée -----------------------------------------------------------------

def advise(*args, **env):
    """hw_advise WORKERS CPU MÉMOIRE CPU_FFMPEG MÉMOIRE_FFMPEG VRAM → (réglages conseillés, avertissements)."""
    script = """set -euo pipefail; A=("$@"); set --; ROOT=$PWD LIB=scripts/lib/install
for f in common options settings questions hardware; do . $LIB/$f.sh; done
hw_advise "${A[@]}"; for l in "${HW_ROWS[@]}"; do echo "${l%%|*}=${ADVICE[${l%%|*}]}"; done; for l in "${HW_WARN[@]}"; do echo "WARN=$l"; done"""
    r = subprocess.run(["bash", "-c", script, "x", *map(str, args)], cwd=REPO, capture_output=True, text=True, env={**os.environ, **env}, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    rows = [line.split("=", 1) for line in r.stdout.splitlines()]
    return {k: v for k, v in rows if k != "WARN"}, [v for k, v in rows if k == "WARN"]


def mb(v):
    return int(v[:-1]) * (1024 if v[-1] == "g" else 1)


def test_hardware_advice_matches_measured_worker_and_grows_with_the_machine():
    """Worker 4 cœurs / 12 Go / GTX 1050 Ti : les réglages validés par les tests de charge ; 24 fils / 32 Go / P4000 : 12 places de 2 CPU et 8 GPU."""
    small, warns = advise(1, 12, 14784, 4, 11939, 4096)
    assert warns == [] and (small["FFMPEG_MAX_CONTAINERS"], small["FFMPEG_MAX_GPU_CONTAINERS"]) == ("4", "6")
    assert (small["FFMPEG_CONTAINER_MEMORY"], small["FFMPEG_CONTAINER_MEMORY_LARGE"]) == ("950m", "2850m")
    assert (small["API_WORKERS"], small["POSTGRES_MEMORY"], small["ES_HEAP"]) == ("4", "2048m", "1024m")
    big, _ = advise(1, 12, 14784, 24, 32000, 8192)
    assert (big["FFMPEG_MAX_CONTAINERS"], big["FFMPEG_MAX_GPU_CONTAINERS"], big["FFMPEG_CONTAINER_MEMORY"]) == ("12", "8", "1250m")
    six, _ = advise(1, 12, 14784, 12, 15900, 8192)                       # 6 cœurs / 12 fils, 16 Go
    assert (six["FFMPEG_MAX_CONTAINERS"], six["FFMPEG_MAX_GPU_CONTAINERS"], six["FFMPEG_CONTAINER_MEMORY"]) == ("6", "6", "1050m")
    two, _ = advise(2, 12, 14784, 24, 32000, 8192)                       # deux workers : total des places CPU, places GPU par worker
    assert (two["FFMPEG_MAX_CONTAINERS"], two["FFMPEG_MAX_GPU_CONTAINERS"]) == ("24", "8")
    assert big["INGEST_CPUS"] == "4" and "INGEST_CPUS" not in small


@pytest.mark.parametrize("args", [(0, 2, 3900, 2, 3900, 0), (0, 4, 7900, 4, 7900, 8192), (0, 4, 15900, 4, 15900, 4096), (0, 12, 32000, 12, 32000, 8192),
                                  (0, 64, 256000, 64, 256000, 24000), (1, 8, 16000, 4, 7900, 0), (4, 16, 32000, 24, 32000, 8192)])
def test_hardware_advice_stays_within_the_limits_of_the_machine(args):
    a, warns = advise(*args)
    workers, _, mem, _, ffmem, _ = args
    gpu, per = int(a["FFMPEG_MAX_GPU_CONTAINERS"]), mb(a["FFMPEG_CONTAINER_MEMORY"])
    share = -(-int(a["FFMPEG_MAX_CONTAINERS"]) // max(1, workers))
    assert 1 <= share and share + gpu <= 24 and gpu <= 10 and per >= 768
    if any("mémoire insuffisante" in w for w in warns):
        assert share + gpu == 1 and mem < 9000
    else:
        assert (share + gpu) * per <= ffmem * 0.8                            # règle du lanceur FFmpeg
    if workers:
        assert mb(a["POSTGRES_MEMORY"]) <= max(512, ffmem // 4)              # sa copie tourne sur le worker


def test_hardware_shown_without_change_and_gpu_detected(repo):
    tool(repo[1], "fake-nvidia-smi", 'echo "8192, Quadro P4000"')
    r = run(repo, "--hardware", MAM_INSTALL_NPROC="12", MAM_INSTALL_MEM_MB="32000")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ce serveur : 12 CPU, 31 Go de mémoire, Quadro P4000 (8 Go)" in r.stdout and "FFMPEG_MAX_GPU_CONTAINERS" in r.stdout and "Aucune modification faite" in r.stdout
    assert not (repo[0] / ".env").exists()


def test_profile_auto_applies_advice_and_options_win(repo, tmp_path):
    hw = {"MAM_INSTALL_NPROC": "12", "MAM_INSTALL_MEM_MB": "32000"}
    r = run(repo, "--no-start", "--yes", "--no-gpu", "--storage-root", str(tmp_path / "st"), "--profile", "auto", "--minio-memory", "3g", **hw)
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(repo[0])
    assert (env["API_WORKERS"], env["POSTGRES_MEMORY"], env["ES_JAVA_OPTS"]) == ("4", "2048m", "-Xms1024m -Xmx1024m")
    assert (env["FFMPEG_MAX_CONTAINERS"], env["FFMPEG_MAX_GPU_CONTAINERS"], env["FFMPEG_CONTAINER_CPUS"]) == ("6", "0", "2")
    assert env["MINIO_MEMORY"] == "3g" and env["INGEST_CPUS"] == "4"
    # Relance sans le profil : rien ne change, même si le serveur a changé.
    assert run(repo, "--no-start", "--yes", MAM_INSTALL_NPROC="12", MAM_INSTALL_MEM_MB="8000").returncode == 0
    assert env_of(repo[0]) == env


def test_hardware_advice_offered_first_then_current_values_kept(repo, tmp_path):
    pw = tmp_path / "gf"
    pw.write_text("mot-de-passe-grafana-2026\n")
    path = {"PATH": f"{repo[1]}:{os.environ['PATH']}"}
    args = ("--no-start", "--no-gpu", "--compose", "--storage-root", str(tmp_path / "st"), "--grafana-user", "admin", "--grafana-password-file", str(pw))
    r = run_tty(repo, [("Configuration [1/2/3]", "")], *args, MAM_INSTALL_NPROC="8", MAM_INSTALL_MEM_MB="24000", **path)
    assert r.returncode == 0 and "Matériel détecté" in r.stdout and "(Entrée : 1)" in r.stdout and "Modifier la capacité" not in r.stdout, r.stdout
    env = env_of(repo[0])
    assert env["API_WORKERS"] == "4" and env["FFMPEG_MAX_CONTAINERS"] == "4" and env["FFMPEG_CONTAINER_CPUS"] == "2"
    # Relance sur un serveur plus gros : les valeurs en place restent proposées par défaut.
    r = run_tty(repo, [("Configuration [1/2/3]", "")], *args, MAM_INSTALL_NPROC="16", MAM_INSTALL_MEM_MB="64000", **path)
    assert r.returncode == 0 and "(Entrée : 3)" in r.stdout, r.stdout[-900:]
    again = env_of(repo[0])
    assert again["API_WORKERS"] == "4" and again["POSTGRES_MEMORY"] == env["POSTGRES_MEMORY"]


# --- Cluster Docker Swarm détecté : proposition du mode réplicas -----------------------------------------------------

def swarm_env(tmp_path, state="active true 1", **extra):
    fake_curl = tmp_path / "curlbin"
    fake_curl.mkdir(exist_ok=True)
    (fake_curl / "curl").write_text("#!/bin/sh\nexit 7\n")
    (fake_curl / "curl").chmod(0o755)
    return {"FAKE_SWARM": state, "MAM_NODE_SECRETS": str(tmp_path / "node-secrets"),
            "PATH": f"{fake_curl}:{os.environ['PATH']}", **extra}


FAKE_SSH = r"""#!/usr/bin/env bash
# Faux ssh : la commande distante est exécutée localement avec le faux docker en mode « worker ».
echo "ssh $*" >> "$FAKE_LOG"
while [ $# -gt 0 ]; do case "$1" in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done
host=$1; shift
[ -z "${FAKE_SSH_DENIED:-}" ] || exit 255
# Commande encodée par rsh/wsh_to (sh -c 'eval "$(echo B64 | base64 -d)"') : journalisée et exécutée en clair.
if [[ "$*" =~ ^sh\ -c\ \'eval\ \"\$\(echo\ ([A-Za-z0-9+/=]*)\ \|\ base64\ -d\)\"\'$ ]]; then
  set -- "$(echo "${BASH_REMATCH[1]}" | base64 -d)"; echo "ssh-cmd $host $*" >> "$FAKE_LOG"
else echo "commande distante non encodée : $*" >&2; exit 97; fi
case "$*" in "timeout 5 bash -c"*) exit "${FAKE_PORT_RC:-0}" ;; esac
# Un worker simulé par hôte, numéroté dans l'ordre d'apparition : wid1/worker1 (dossier worker-home), wid2/worker2
# (worker-home2)…
grep -qxF "$host" "$FAKE_STATE/hosts" 2>/dev/null || echo "$host" >> "$FAKE_STATE/hosts"
w=$(grep -nxF "$host" "$FAKE_STATE/hosts" | cut -d: -f1)
home=$FAKE_REMOTE_HOME; [ "$w" = 1 ] || home=$FAKE_REMOTE_HOME$w
# Groupe du socket Docker du worker (FAKE_WORKER_GID, ou FAKE_WORKER_GID2 pour le 2e) ; 999 par défaut.
if [ "$*" = "stat -c %g /var/run/docker.sock" ]; then v=FAKE_WORKER_GID; [ "$w" = 1 ] || v=FAKE_WORKER_GID$w
  echo "${!v:-${FAKE_WORKER_GID:-999}}"; exit 0; fi
mkdir -p "$home"
FAKE_REMOTE=1 FAKE_W=$w HOME="$home" exec bash -c "$*"
"""


def worker_env(tmp_path, **extra):
    ssh = tmp_path / "fake-ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o755)
    secrets = tmp_path / "node-secrets"
    secrets.mkdir(exist_ok=True)
    for name in ("database_url", "mounter_token"):           # écrits par « swarm.sh secrets » sur le manager
        (secrets / name).write_text(f"valeur-{name}")
    return {"MAM_SSH": str(ssh), "FAKE_REMOTE_HOME": str(tmp_path / "worker-home"), "FAKE_LABELED": "1", **extra}


def test_two_nodes_manager_and_worker(repo, tmp_path):
    """--worker : le worker rejoint le cluster (jeton par l'entrée standard, puis renouvelé), étiquettes manager data +
    app / worker media, images copiées par SSH, capacité FFmpeg calculée sur le worker, service de montage
    secondaire démarré sur le worker avec ses secrets 0600 ; adresse SRT annoncée = worker."""
    root, _, _, log = repo
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--yes", "--storage-root", "/srv/mam/storages",
                  MAM_INSTALL_NPROC="4", **worker_env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    assert "worker: docker swarm join --token" in calls
    assert not [l for l in calls.splitlines() if l.startswith("ssh ") and "SWMTKN" in l]   # jamais en argument local
    assert "swarm join-token --rotate -q worker" in calls
    assert "node update --label-add mam.media=true worker1" in calls
    assert "node update --label-add mam.data=true node1" in calls and "node update --label-add mam.app=true node1" in calls
    assert "mam.media=true node1" not in calls                                           # FFmpeg jamais sur le manager
    assert calls.count("worker: docker load") == 3              # runtime, media, mounter ; pas recopiées au déploiement
    ov = dict(l.split("=", 1) for l in (root / "deploy/swarm/local.override.env").read_text().splitlines()
              if "=" in l and not l.startswith("#"))
    assert ov["MAM_WORKERS"] == '"mam@192.168.1.83"'
    cpus = os.cpu_count()                                                                # nproc du « worker » simulé
    assert float(ov["FFMPEG_CONTAINER_CPUS"]) == max(1, min(8, int(cpus / 4 * 2) / 2))
    home = tmp_path / "worker-home" / ".mam-node"
    assert (home / "storage-mounter.yml").read_text() == (root / "deploy/swarm/node/storage-mounter.yml").read_text()
    for name in ("database_url", "mounter_token", "mounter_peer_token"):
        f = home / "secrets" / name
        assert f.read_text() == (tmp_path / "node-secrets" / name).read_text()
        assert oct(f.stat().st_mode & 0o777) == "0o600"
    assert oct((home / "secrets").stat().st_mode & 0o777) == "0o700"
    assert len((tmp_path / "node-secrets" / "mounter_peer_token").read_text()) == 48
    assert "worker: docker compose -f storage-mounter.yml up -d" in calls
    assert "INGEST_PUBLIC_HOST=192.168.1.83" in (root / "deploy/swarm/mam.env").read_text()
    assert "node update --label-add mam.ingest=true worker1" in calls                    # un seul worker : il a l'ingest
    assert "API et données sur node1 ; FFmpeg sur mam@192.168.1.83 ; ingest SRT sur mam@192.168.1.83" in r.stdout


def test_worker_moving_ffmpeg_off_the_manager_asks_first(repo, tmp_path):
    env = worker_env(tmp_path, FAKE_SELF_LABELS='{"mam.data":"true","mam.media":"true"}')
    root, _, _, log = repo
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--yes", "--no-start", "--no-build",
                  "--storage-root", "/srv/mam/storages", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "vont passer de ce serveur au(x) worker(s)" in r.stdout
    assert "node update --label-rm mam.media node1" in log.read_text() and "node update --label-rm mam.ingest node1" in log.read_text()


def test_several_workers_share_ffmpeg_and_first_takes_ingest(repo, tmp_path):
    """Plusieurs workers : chacun rejoint le cluster, étiqueté media ; le premier seul porte l'ingest ; images et
    service de montage sur chacun ; limite du cluster 12 par défaut, CPU par conteneur calculés sur la part d'un
    worker ; adresse SRT = premier worker."""
    root, _, _, log = repo
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--worker", "mam@192.168.1.84", "--yes",
                  "--storage-root", "/srv/mam/storages", MAM_INSTALL_NPROC="4", **worker_env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    for n in (1, 2):
        assert f"node update --label-add mam.media=true worker{n}" in calls
    assert "node update --label-add mam.ingest=true worker1" in calls
    assert "node update --label-rm mam.ingest worker2" in calls and "mam.ingest=true worker2" not in calls
    assert calls.count("worker: docker load") == 6                         # 3 images sur chacun des deux workers
    assert calls.count("worker: docker compose -f storage-mounter.yml up -d") == 2
    ov = dict(l.split("=", 1) for l in (root / "deploy/swarm/local.override.env").read_text().splitlines()
              if "=" in l and not l.startswith("#"))
    assert ov["MAM_WORKERS"] == '"mam@192.168.1.83 mam@192.168.1.84"' and ov["FFMPEG_MAX_CONTAINERS"] == "12"
    cpus = os.cpu_count()                                                    # nproc des « workers » simulés
    assert float(ov["FFMPEG_CONTAINER_CPUS"]) == max(1, min(8, int(cpus / 6 * 2) / 2))   # 12 places / 2 workers = 6
    assert "INGEST_PUBLIC_HOST=192.168.1.83" in (root / "deploy/swarm/mam.env").read_text()
    assert (tmp_path / "worker-home2" / ".mam-node" / "secrets" / "mounter_peer_token").exists()


def test_launcher_uses_docker_group_of_workers(repo, tmp_path):
    """Le lanceur FFmpeg tourne sur les workers : DOCKER_GID = groupe du socket des workers, pas du manager."""
    root, _, sock, _ = repo
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--yes", "--storage-root", "/srv/mam/storages",
                  **worker_env(tmp_path, FAKE_WORKER_GID="956"))
    assert r.returncode == 0, r.stdout + r.stderr
    ov = (root / "deploy/swarm/local.override.env").read_text()
    assert "DOCKER_GID=956\n" in ov and f"manager : {sock.stat().st_gid}" in r.stdout


def test_workers_with_different_docker_groups_refused(repo, tmp_path):
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--worker", "mam@192.168.1.84", "--yes",
                  "--storage-root", "/srv/mam/storages",
                  **worker_env(tmp_path, FAKE_WORKER_GID="956", FAKE_WORKER_GID2="968"))
    assert r.returncode != 0 and "groupmod -g 956 docker" in r.stdout + r.stderr, r.stdout + r.stderr


@pytest.mark.parametrize("extra,why", [
    ({"FAKE_SSH_DENIED": "1"}, "ssh-copy-id"),
    ({"FAKE_PORT_RC": "1"}, "ouvrir 2377/tcp"),
])
def test_worker_guards(repo, tmp_path, extra, why):
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--yes", "--storage-root", "/srv/mam/storages",
                  **worker_env(tmp_path, **extra))
    assert r.returncode != 0 and why in (r.stdout + r.stderr), r.stdout + r.stderr


def test_worker_ssh_runs_as_sudo_caller(repo, tmp_path):
    """Lancé par sudo : ssh vers le worker avec le compte appelant (sa clé), jamais avec celui de root."""
    root, bin_dir, _, log = repo
    env = worker_env(tmp_path, FAKE_SSH_DENIED="1", SUDO_USER="alice")
    (bin_dir / "ssh").write_text(pathlib.Path(env.pop("MAM_SSH")).read_text())
    (bin_dir / "id").write_text('#!/usr/bin/env bash\n[ "$*" = -u ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n')
    (bin_dir / "sudo").write_text('#!/usr/bin/env bash\necho "sudo $*" >> "$FAKE_LOG"\n'
                                  'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
    for f in ("ssh", "id", "sudo"):
        (bin_dir / f).chmod(0o755)
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--yes", "--storage-root", "/srv/mam/storages",
                  **env)
    assert r.returncode != 0 and "compte alice" in (r.stdout + r.stderr), r.stdout + r.stderr
    assert "sudo -u alice -H -- ssh -o BatchMode=yes" in log.read_text()


@pytest.mark.parametrize("args,why", [
    (["--worker", "mam@host;rm -rf /"], "USER@HÔTE"),
    (["--worker", "mam@h", "--compose"], "incompatible avec --compose"),
    (["--worker", "a,b,c,d,e"], "4 workers au plus"),
    (["--worker", "mam@h", "--worker", "mam@h"], "deux fois"),
])
def test_worker_option_validated(repo, tmp_path, args, why):
    r = run_swarm(repo, tmp_path, *args, "--storage-root", str(tmp_path / "st"), **worker_env(tmp_path))
    assert r.returncode != 0 and why in (r.stdout + r.stderr)


def run_swarm(repo, tmp_path, *args, **extra):
    env = swarm_env(tmp_path, **extra)
    path = env.pop("PATH")
    root, bin_dir, sock, log = repo
    return run(repo, *args, PATH=f"{bin_dir}:{path}", **env)


def test_swarm_detected_with_yes_stays_compose_and_suggests(repo, tmp_path):
    r = run_swarm(repo, tmp_path, "--yes", "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cluster Swarm détecté" in r.stdout and "--swarm" in r.stdout              # proposé, jamais imposé
    assert (repo[0] / ".env").exists() and not (repo[0] / "deploy/swarm/local.override.env").exists()


def test_swarm_install_with_replicas_and_capacity(repo, tmp_path):
    root, _, _, log = repo
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--replicas", "3", "--worker-replicas", "2", "--profile", "station",
                  "--api-port", "8080", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    ov = dict(l.split("=", 1) for l in (root / "deploy/swarm/local.override.env").read_text().splitlines() if "=" in l and not l.startswith("#"))
    assert (ov["API_REPLICAS"], ov["INDEXER_REPLICAS"], ov["TRANSCODER_REPLICAS"]) == ("3", "2", "2")
    assert (ov["API_WORKERS"], ov["API_MEMORY"], ov["FFMPEG_MAX_CONTAINERS"], ov["MAM_HTTP_PORT"]) == ("4", "2g", "5", "8080")
    assert ov["MAM_PUBLIC_URL"].startswith("http://") and ov["MAM_PUBLIC_URL"].endswith(":8080")   # rappel des workflows
    assert ov["ES_JAVA_OPTS"] == '"-Xms1024m -Xmx1024m"' and ov["POSTGRES_SHARED_BUFFERS"] == "256MB"
    assert (root / "deploy/swarm/mam.env").exists()
    calls = log.read_text()
    assert "node update --label-add mam.data=true node1" in calls and "node update --label-add mam.media=true node1" in calls
    assert "node update --label-add mam.app=true node1" in calls                     # un nœud : les trois rôles
    assert "build --target runtime" in calls and "secret inspect mam_postgres_password" in calls
    assert "stack deploy" in calls and "-c deploy/swarm/stack.local.yml" in calls
    assert not (root / ".env").exists()                                              # rien de Compose
    # swarm.sh lit bien les réglages du cluster après local.env
    out = subprocess.run(["bash", "-c", "source <(sed -n '/^load_env()/,/^}/p' scripts/swarm.sh); images() { :; }; "
                          "die() { echo \"$*\"; exit 1; }; SWARM_DIR=deploy/swarm; load_env local; echo $API_REPLICAS $FFMPEG_MAX_CONTAINERS"],
                         cwd=root, capture_output=True, text=True)
    assert out.stdout.strip() == "3 5", out.stdout + out.stderr


def test_swarm_https_production_is_remembered(repo, tmp_path):
    """--https : production.env (noms), pile de production (Traefik), choix mémorisé ; --no-https : HTTP direct."""
    root, _, _, log = repo
    base = ("--swarm", "--yes", "--storage-root", str(tmp_path / "st"), "--no-build")
    r = run_swarm(repo, tmp_path, *base, "--https", "theia.invalid")
    assert r.returncode == 0, r.stdout + r.stderr
    pe = (root / "deploy/swarm/production.env").read_text()
    assert "MAM_HOST=theia.invalid\n" in pe and "GRAFANA_HOST=grafana.theia.invalid\n" in pe
    assert "GRAFANA_PUBLIC_URL=https://grafana.theia.invalid\n" in pe
    assert "MAM_INSTALL_DEPLOY=prod" in (root / "deploy/swarm/local.override.env").read_text()
    calls = log.read_text()
    assert "-c deploy/swarm/stack.prod.yml" in calls and "stack.local.yml" not in calls
    assert "https://theia.invalid" in r.stdout and "DNS : faire pointer theia.invalid" in r.stdout
    log.write_text("")
    r = run_swarm(repo, tmp_path, *base)                       # relance sans option : production conservée
    assert r.returncode == 0 and "-c deploy/swarm/stack.prod.yml" in log.read_text(), r.stdout + r.stderr
    assert "MAM_HOST=theia.invalid" in (root / "deploy/swarm/production.env").read_text()
    log.write_text("")
    r = run_swarm(repo, tmp_path, *base, "--no-https")
    assert r.returncode == 0 and "-c deploy/swarm/stack.local.yml" in log.read_text(), r.stdout + r.stderr
    assert "MAM_INSTALL_DEPLOY=local" in (root / "deploy/swarm/local.override.env").read_text()


@pytest.mark.parametrize("args,msg", [
    (["--https", "mam"], "--https : nom DNS"),
    (["--https", "mam.lan;rm"], "--https : nom DNS"),
    (["--https", "mam.lan", "--tls-cert", "/nonexistent"], "les deux fichiers PEM"),
    (["--no-https", "--grafana-host", "g.lan"], "sans objet"),
])
def test_https_options_validated(repo, args, msg):
    r = run(repo, *args)
    assert r.returncode != 0 and msg in r.stdout + r.stderr


def test_swarm_https_ip_access(repo, tmp_path):
    """Production : accès aussi par adresse IP (défaut : adresse du manager), mémorisé ; --https-ip off : par le nom."""
    root, _, _, log = repo
    base = ("--swarm", "--yes", "--storage-root", str(tmp_path / "st"), "--no-build", "--https", "theia.invalid")
    r = run_swarm(repo, tmp_path, *base)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "MAM_HOST_IPS=10.0.0.1\n" in (root / "deploy/swarm/production.env").read_text()
    assert "-c deploy/swarm/stack.prod.ip.yml" in log.read_text() and "https://10.0.0.1 (Grafana : https://10.0.0.1:3000 ; Traefik : https://10.0.0.1:8443)" in r.stdout
    assert "Tableau de bord Traefik : https://traefik.theia.invalid" in r.stdout
    log.write_text("")
    r = run_swarm(repo, tmp_path, *base, "--https-ip", "off")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "MAM_HOST_IPS=\n" in (root / "deploy/swarm/production.env").read_text()
    assert "stack.prod.ip.yml" not in log.read_text() and "accès par le nom seulement" in r.stdout
    r = run_swarm(repo, tmp_path, *base)                       # refus mémorisé
    assert "MAM_HOST_IPS=\n" in (root / "deploy/swarm/production.env").read_text()
    r = run_swarm(repo, tmp_path, *base, "--https-ip", "192.168.5.9,10.1.1.1")
    assert "MAM_HOST_IPS=192.168.5.9,10.1.1.1\n" in (root / "deploy/swarm/production.env").read_text()
    assert run(repo, "--https", "a.lan", "--https-ip", "300.1.1.1").returncode != 0


def test_swarm_mode_asked_in_terminal(repo, tmp_path):
    """Interactif : mode demandé (local ou production), puis nom DNS et accès par adresse IP."""
    root, bin_dir, _, log = repo
    env = swarm_env(tmp_path)
    path = env.pop("PATH")
    keys = [("Choix [1/2]", "3"), ("Choix [1/2]", "2"), ("Nom DNS de Theia", "mam"), ("Nom DNS de Theia", "theia.invalid"),
            ("Garder aussi l'accès par adresse IP", "o"), ("nouveau nom ou mot de passe", "n"),
            ("nouveau nom ou mot de passe pour le tableau de bord Traefik", "n")]
    r = run_tty(repo, keys, "--swarm", "--no-build", "--storage-root", str(tmp_path / "st"),
                PATH=f"{bin_dir}:{path}", **env)
    assert r.returncode == 0, r.stdout
    assert "1) local" in r.stdout and "2) production" in r.stdout and "Réponse attendue : 1 ou 2" in r.stdout
    pe = (root / "deploy/swarm/production.env").read_text()
    assert "MAM_HOST=theia.invalid\n" in pe and "MAM_HOST_IPS=10.0.0.1\n" in pe
    assert "-c deploy/swarm/stack.prod.yml" in log.read_text()
    # Relance : production proposée par défaut (Entrée), puis local choisi.
    log.write_text("")
    r = run_tty(repo, [("Choix [1/2] (Entrée : 2)", "1"), ("nouveau nom ou mot de passe", "n")], "--swarm", "--no-build", "--storage-root", str(tmp_path / "st"),
                PATH=f"{bin_dir}:{path}", **env)
    assert r.returncode == 0, r.stdout
    assert "-c deploy/swarm/stack.local.yml" in log.read_text()


def test_swarm_install_asks_grafana_admin_first_time(repo, tmp_path):
    """--swarm : le compte Grafana est demandé (ici par fichier) avant les secrets, comme en Compose ; repris par
    « swarm.sh secrets » (jamais un mot de passe aléatoire à la place), jamais affiché ; rien si le secret existe."""
    root, _, _, log = repo
    pw = tmp_path / "gf-pass"
    pw.write_text("mot-de-passe-grafana-12\n")
    base = ("--swarm", "--yes", "--storage-root", str(tmp_path / "st"), "--grafana-user", "regie")
    r = run_swarm(repo, tmp_path, *base, "--grafana-password-file", str(pw), FAKE_NO_GF_SECRET="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Administrateur Grafana" in r.stdout and "mot-de-passe-grafana-12" not in r.stdout + r.stderr
    assert (root / "secrets/grafana_admin_password").read_text() == "mot-de-passe-grafana-12"
    assert "repris de secrets/grafana_admin_password : mam_grafana_admin_password" in r.stdout + r.stderr
    assert "GRAFANA_ADMIN_USER=regie" in (root / "deploy/swarm/local.override.env").read_text()
    # Relance, secret déjà créé : rien n'est redemandé, l'utilisateur est conservé.
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "administrateur Grafana « regie » conservé" in r.stdout and "mot de passe saisi" not in r.stdout
    assert "GRAFANA_ADMIN_USER=regie" in (root / "deploy/swarm/local.override.env").read_text()


FAKE_GRAFANA_CURL = r"""#!/usr/bin/env bash
cfg=""; [[ " $* " == *" -K - "* ]] && cfg=$(cat)
case "$*" in
  *api/health*) exit 0 ;;
  *"-X PUT"*) echo "PUT $*" >> "$FAKE_LOG"; exit 0 ;;
  *api/user*) [[ "$cfg" == 'user = "admin:'* ]] || exit 22
              echo "AUTH-OK" >> "$FAKE_LOG"; echo '{"id":1,"login":"admin","email":"admin@localhost"}' ;;
esac
"""


def test_swarm_existing_grafana_credentials_changed_after_deploy(repo, tmp_path):
    """Grafana déjà installé (secret existant) + --reset-grafana-credentials : nouveau compte demandé AVANT le reste,
    puis appliqué après le déploiement (grafana cli pour le mot de passe, API pour le nom), sans l'afficher."""
    root, bin_dir, _, log = repo
    (bin_dir / "curl").write_text(FAKE_GRAFANA_CURL)
    (bin_dir / "curl").chmod(0o755)
    pw = tmp_path / "gf-pass"
    pw.write_text("nouveau-mot-de-passe-12\n")
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--storage-root", str(tmp_path / "st"), "--reset-grafana-credentials",
                  "--grafana-user", "regie", "--grafana-password-file", str(pw), FAKE_GRAFANA_CID="gf1",
                  MAM_GRAFANA_WAIT="2")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert out.index("Administrateur Grafana") < out.index("Images")             # demandé avant le reste
    calls = log.read_text()
    assert "exec -i gf1 grafana cli admin reset-admin-password --password-from-stdin" in calls
    assert (tmp_path / "state" / "gf-stdin").read_text() == "nouveau-mot-de-passe-12\n"
    assert "AUTH-OK" in calls and '"login":"regie"' in calls and "renommé : admin → regie" in out
    assert "nouveau-mot-de-passe-12" not in out and "nouveau-mot-de-passe-12" not in calls


def test_swarm_warns_when_postgres_connections_may_run_out(repo, tmp_path):
    """Pire cas processus × (DB_POOL_SIZE + DB_MAX_OVERFLOW) au-delà de max_connections : avertissement explicite."""
    base = ("--swarm", "--yes", "--storage-root", str(tmp_path / "st"), "--no-build")
    r = run_swarm(repo, tmp_path, *base)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "connexions en pointe" not in r.stdout + r.stderr                # défaut : 2 × 2 + 7 processus × 15 ≤ 200
    r = run_swarm(repo, tmp_path, *base, "--replicas", "8", "--api-workers", "4")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PostgreSQL : jusqu'à" in r.stdout + r.stderr and "max_connections=200" in r.stdout + r.stderr


@pytest.mark.parametrize("extra,args,why", [
    ({"FAKE_SWARM": "inactive false 0"}, ["--swarm"], "aucun cluster Swarm actif"),
    ({"FAKE_SWARM": "active false 3"}, ["--swarm"], "pas un manager"),
    ({"FAKE_STACK": "1"}, ["--yes"], "déjà déployée"),
    ({"FAKE_COMPOSE_UP": "postgres api mounter"}, ["--swarm", "--yes"], "pile Compose « mam » tourne encore"),
    ({"FAKE_SWARM": "active true 3"}, ["--swarm", "--yes"], "sans étiquettes complètes"),
    ({}, ["--swarm", "--replicas", "9"], "--replicas : 1 à 8"),
])
def test_swarm_guards(repo, tmp_path, extra, args, why):
    r = run_swarm(repo, tmp_path, *args, "--storage-root", str(tmp_path / "st"), **extra)
    assert r.returncode != 0 and why in (r.stdout + r.stderr), r.stdout + r.stderr


def test_swarm_rerun_ignores_node_mounter(repo, tmp_path):
    """Relance en Swarm : le service de montage du nœud (Compose, projet « mam ») n'est pas une pile Compose à migrer."""
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--no-build", "--storage-root", str(tmp_path / "st"), FAKE_COMPOSE_UP="mounter")
    assert r.returncode == 0 and "tourne encore" not in r.stdout + r.stderr, r.stdout + r.stderr


def test_compose_option_skips_swarm_question(repo, tmp_path):
    r = run_swarm(repo, tmp_path, "--compose", "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0 and "installation Compose demandée (--compose)" in r.stdout


def fake_systemctl(tmp_path, state):
    f = tmp_path / "fake-systemctl"
    f.write_text(f"#!/usr/bin/env bash\n[ \"$1 $2\" = 'is-enabled docker' ] && echo {state}\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return str(f)


@pytest.mark.parametrize("state, enabled", [("enabled", True), ("disabled", False)])
def test_docker_boot_start_checked(repo, tmp_path, state, enabled):
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"),
            MAM_INSTALL_SYSTEMCTL=fake_systemctl(tmp_path, state))
    assert r.returncode == 0, r.stdout + r.stderr
    assert ("Docker démarré au boot" in r.stdout) is enabled
    assert ("ne repartira pas après un redémarrage" in r.stdout) is not enabled


def test_core_services_restart_after_reboot():
    import yaml
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    assert {n for n, s in services.items() if s.get("restart") != "unless-stopped"} == {"db-backup-init"}   # crée un dossier, puis s'arrête


# --- Réglages de l'application sans éditer .env : options, --set, questions au lancement ---------------------------

def test_settings_options_written_to_env_and_kept(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--logs-retention", "14", "--audit-retention", "180",
            "--jobs-retention", "0", "--metrics-retention", "4w", "--proxy-height", "720", "--set", "PROXY_CRF=26")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert (env["LOGS_RETENTION_DAYS"], env["AUDIT_RETENTION_DAYS"], env["JOBS_RETENTION_DAYS"]) == ("14", "180", "0")
    assert (env["PROMETHEUS_RETENTION"], env["PROXY_MAX_HEIGHT"], env["PROXY_CRF"]) == ("4w", "720", "26")
    assert "réglage AUDIT_RETENTION_DAYS=180 (.env)" in r.stdout
    again = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"))           # relance : valeurs conservées
    assert again.returncode == 0 and "réglage " not in again.stdout
    assert env_of(root)["AUDIT_RETENTION_DAYS"] == "180" and env_of(root)["PROXY_CRF"] == "26"


@pytest.mark.parametrize("args,why", [
    (["--set", "S3_SECRET_KEY=x"], "secret, jamais en argument"),
    (["--set", "POSTGRES_USER=x"], "valeur interne de l'installation"),
    (["--set", "FFMPEG_MAX_CONTAINERS=6"], "utiliser l'option --ffmpeg-max"),
    (["--set", "MAM_INSTALL_LOGS=0"], "choix mémorisé par le script"),
    (["--set", "NIMPORTE_QUOI=1"], "variable inconnue"),
    (["--set", "PROXY_CRF=26;rm -rf /"], "valeur limitée"),
    (["--set", "PROXY_CRF"], "CLÉ=VALEUR attendu"),
    (["--logs-retention", "0"], "valeur invalide"),
    (["--audit-retention", "dix"], "valeur invalide"),
    (["--metrics-retention", "15"], "valeur invalide"),
])
def test_settings_refused(repo, args, why):
    r = run(repo, "--no-start", *args)
    assert r.returncode != 0 and why in r.stdout + r.stderr, r.stdout + r.stderr
    assert not (repo[0] / ".env").exists()                                              # refusé avant toute écriture


def test_settings_listing(repo):
    r = run(repo, "--settings")
    assert r.returncode == 0, r.stdout + r.stderr
    for k in ("API_WORKERS", "API_MEMORY", "FFMPEG_MAX_CONTAINERS", "LOGS_RETENTION_DAYS", "AUDIT_RETENTION_DAYS", "JOBS_RETENTION_DAYS", "PROMETHEUS_RETENTION", "PROXY_MAX_HEIGHT",
              "PROXY_CRF", "SESSION_TTL_SECONDS"):
        assert k in r.stdout, k
    for k in ("POSTGRES_PASSWORD", "S3_SECRET_KEY", "MAM_SECRET_KEY", "LAUNCHER_TOKEN", "POSTGRES_USER"):
        assert k not in r.stdout, k
    head, others = r.stdout.split("Autres variables acceptées", 1)
    assert all(k in head for k in ("API_WORKERS", "API_MEMORY", "FFMPEG_MAX_CONTAINERS"))   # capacité : en tête
    assert "FFMPEG_MAX_CONTAINERS" not in others and "API_WORKERS" not in others            # pas par --set
    assert not (repo[0] / ".env").exists()


def test_settings_asked_at_launch(repo, tmp_path):
    root = repo[0]
    keys = [("Modifier la capacité", "o"), ("(API_WORKERS)", "20"), ("(API_WORKERS)", "4"), ("(API_MEMORY)", ""),
            ("(FFMPEG_MAX_CONTAINERS)", "25"), ("(FFMPEG_MAX_CONTAINERS)", "6"), ("(FFMPEG_CPUS)", ""), ("(ES_HEAP)", ""), ("(POSTGRES_MEMORY)", ""), ("(MINIO_MEMORY)", ""), (GPU_QUESTION, "11"), (GPU_QUESTION, "2"), ("Modifier les durées", "o"), ("(LOGS_RETENTION_DAYS)", "abc"), ("(LOGS_RETENTION_DAYS)", "21"),
            ("(AUDIT_RETENTION_DAYS)", ""), ("(JOBS_RETENTION_DAYS)", "60"), ("(PROMETHEUS_RETENTION)", "4w"),
            ("(PROXY_MAX_HEIGHT)", ""), ("Modifier les ressources", ""), ("Nom de l'administrateur Grafana", "admin"), ("Mot de passe de admin", PW),
            ("Confirmer", PW)]
    r = run_tty(repo, keys, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout
    assert "valeur invalide" in r.stdout
    env = env_of(root)
    assert (env["LOGS_RETENTION_DAYS"], env["JOBS_RETENTION_DAYS"], env["PROMETHEUS_RETENTION"]) == ("21", "60", "4w")
    assert (env["AUDIT_RETENTION_DAYS"], env["PROXY_MAX_HEIGHT"]) == ("90", "576")      # Entrée : valeur inchangée
    # Capacité : comme --api-workers 4 --ffmpeg-max 6 ; mémoire de l'API laissée en auto → 4 × 512 Mo.
    assert (env["API_WORKERS"], env["API_MEMORY"], env["FFMPEG_MAX_CONTAINERS"]) == ("4", "2048m", "6")
    assert env["FFMPEG_MAX_GPU_CONTAINERS"] == "2"                                    # places GPU : réponse retenue
    assert "ATTENTION" in r.stdout and "aucun .env" in r.stdout


def test_components_and_network_asked_at_launch(repo, tmp_path):
    # Composants et réseau demandés au lancement : les réponses valent les options (--no-logs, --api-port…).
    keys = [("Modifier les composants", "o"), ("Logs dans Grafana", "n"), ("Documentation interactive", "n"),
            ("GPU NVIDIA", "n"), ("Ingest MXL", "n"), ("Modifier le réseau", "o"), ("Port de l'interface", "70000"),
            ("Port de l'interface", "8081"), ("Adresse d'écoute de l'interface", ""), ("Adresse d'écoute de Grafana", ""),
            ("Adresse d'écoute SRT", ""), ("logiciel de rédaction, MOS", "0.0.0.0"), ("Ports UDP SRT", "9000-9010"), ("Adresse annoncée aux émetteurs", ""),
            ("Environnement inscrit", "staging")]
    r = run_tty(repo, keys, "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout
    assert "valeur invalide : port" in r.stdout and "Supervision (Grafana" not in r.stdout   # sans logs : pas de supervision
    env = env_of(repo[0])
    assert (env["MAM_INSTALL_LOGS"], env["MAM_INSTALL_MONITORING"], env["MAM_INSTALL_SWAGGER"]) == ("0", "0", "0")
    assert (env["MAM_INSTALL_GPU"], env["MAM_INSTALL_MXL"], env["FFMPEG_NVENC"]) == ("off", "off", "off")
    assert (env["MAM_API_PORT"], env["INGEST_PORT_MIN"], env["INGEST_PORT_MAX"], env["MAM_ENV"]) == ("8081", "9000", "9010", "staging")
    assert env["MAM_API_BIND"] == "0.0.0.0" and env["INGEST_PUBLIC_HOST"] == ""           # Entrée : inchangé
    assert (env["INGEST_BIND"], env["MOS_BIND"]) == ("127.0.0.1", "0.0.0.0")


def test_capacity_option_not_asked_again(repo, tmp_path):
    keys = [("Modifier la capacité", "o"), ("(API_WORKERS)", ""), ("(API_MEMORY)", ""), ("(FFMPEG_CPUS)", ""), ("(ES_HEAP)", ""), ("(POSTGRES_MEMORY)", ""), ("(MINIO_MEMORY)", ""), ("Modifier les durées", "o")] + \
           [(f"({k})", "") for k in ("LOGS_RETENTION_DAYS", "AUDIT_RETENTION_DAYS", "JOBS_RETENTION_DAYS",
                                     "PROMETHEUS_RETENTION", "PROXY_MAX_HEIGHT")] + \
           [("Modifier les ressources", ""), ("Nom de l'administrateur Grafana", "admin"), ("Mot de passe de admin", PW), ("Confirmer", PW)]
    r = run_tty(repo, keys, "--no-start", "--ffmpeg-max", "3", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout
    assert "3 (option)" in r.stdout and "(FFMPEG_MAX_CONTAINERS)" not in r.stdout
    assert env_of(repo[0])["FFMPEG_MAX_CONTAINERS"] == "3"


def test_gpu_places_option_and_auto(repo, tmp_path):
    """Places GPU : auto → 6 avec le GPU, 0 avec --no-gpu ; --ffmpeg-gpu-max N retenu ; valeur hors bornes refusée."""
    st = ("--storage-root", str(tmp_path / "st"))
    r = run(repo, "--no-start", "--yes", "--ffmpeg-gpu-max", "11", *st)
    assert r.returncode != 0 and "--ffmpeg-gpu-max" in r.stdout + r.stderr
    r = run(repo, "--no-start", "--yes", *st)
    assert r.returncode == 0, r.stdout + r.stderr
    assert env_of(repo[0])["FFMPEG_MAX_GPU_CONTAINERS"] == "6"
    r = run(repo, "--no-start", "--yes", "--ffmpeg-gpu-max", "auto", "--no-gpu", *st)
    assert r.returncode == 0, r.stdout + r.stderr
    assert env_of(repo[0])["FFMPEG_MAX_GPU_CONTAINERS"] == "0"
    r = run(repo, "--no-start", "--yes", "--ffmpeg-gpu-max", "3", *st)
    assert r.returncode == 0, r.stdout + r.stderr
    assert env_of(repo[0])["FFMPEG_MAX_GPU_CONTAINERS"] == "3"
    r = run(repo, "--no-start", "--yes", "--set", "FFMPEG_MAX_GPU_CONTAINERS=2", *st)
    assert r.returncode != 0 and "--ffmpeg-gpu-max" in r.stdout + r.stderr          # option dédiée, pas --set


def test_gpu_places_are_a_question(repo, tmp_path):
    """Conteneurs GPU : demandés sans passer par « Modifier la capacité ? », retenus à la relance ; pas demandés avec
    l'option ni sans GPU."""
    st = ("--no-start", "--storage-root", str(tmp_path / "st"))
    first = [("Nom de l'administrateur Grafana", "admin"), ("Mot de passe de admin", PW), ("Confirmer", PW)]
    r = run_tty(repo, [(GPU_QUESTION, "11"), (GPU_QUESTION, "8"), *first], *st)
    assert r.returncode == 0 and "valeur invalide (auto ou 0 à 10)" in r.stdout, r.stdout
    assert env_of(repo[0])["FFMPEG_MAX_GPU_CONTAINERS"] == "8"
    r = run_tty(repo, first, *st)                                                 # Entrée : valeur conservée
    assert r.returncode == 0 and "(FFMPEG_MAX_GPU_CONTAINERS) [8]" in r.stdout, r.stdout
    assert env_of(repo[0])["FFMPEG_MAX_GPU_CONTAINERS"] == "8"
    r = run_tty(repo, first, *st, "--ffmpeg-gpu-max", "3")
    assert r.returncode == 0 and GPU_QUESTION not in r.stdout, r.stdout
    r = run_tty(repo, first, *st, "--no-gpu")
    assert r.returncode == 0 and GPU_QUESTION not in r.stdout, r.stdout


def test_start_warning_declined_changes_nothing(repo, tmp_path):
    r = run_tty(repo, [("La configuration est-elle correcte", "n")], "--no-start", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout
    assert "Installation annulée" in r.stdout and "Modifier la capacité" not in r.stdout
    assert not (repo[0] / ".env").exists() and not repo[3].exists()                      # ni fichier, ni appel docker


def test_swarm_settings_go_to_mam_env_and_reach_stack_files(repo, tmp_path):
    root = repo[0]
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--audit-retention", "120", "--set", "PROXY_CRF=26",
                  "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    mam_env = (root / "deploy/swarm/mam.env").read_text()
    assert "\nAUDIT_RETENTION_DAYS=120\n" in mam_env and "\nPROXY_CRF=26\n" in mam_env
    assert not (root / ".env").exists()
    # swarm.sh : les lignes simples de mam.env servent aussi aux fichiers de pile (Loki) ; jamais interprétées.
    with open(root / "deploy/swarm/mam.env", "a") as f:
        f.write("EVIL=$(touch pwned)\n")
    out = subprocess.run(["bash", "-c", "source <(sed -n '/^load_env()/,/^}/p' scripts/swarm.sh); images() { :; }; "
                          "die() { echo \"$*\"; exit 1; }; SWARM_DIR=deploy/swarm; load_env local; "
                          "echo \"$AUDIT_RETENTION_DAYS ${EVIL:-absent} $API_REPLICAS\""],
                         cwd=root, capture_output=True, text=True)
    assert out.stdout.strip() == "120 absent 2", out.stdout + out.stderr
    assert not (root / "pwned").exists()


# --- Ressources par service (CPU, mémoire) : options dédiées, questions, Compose et Swarm -----------------------------

RESOURCE_KEYS = ("FFMPEG_CONTAINER_MEMORY", "TRANSCODER_CPUS", "TRANSCODER_MEMORY", "INGEST_CPUS", "INGEST_MEMORY",
                 "INDEXER_CPUS", "INDEXER_MEMORY", "WORKFLOW_CPUS", "WORKFLOW_MEMORY", "FFMPEG_CONTAINER_MEMORY_LARGE",
                 "FFMPEG_CONTAINER_MEMORY_GPU", "PROMETHEUS_MEMORY", "LOKI_MEMORY")


def test_resource_options_written_to_env_and_kept(repo, tmp_path):
    root = repo[0]
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--ffmpeg-memory", "2g", "--ingest-cpus", "3",
            "--ingest-memory", "2G", "--indexer-cpus", "1", "--indexer-memory", "512m", "--transcoder-cpus", "1.5",
            "--prometheus-memory", "1g", "--loki-memory", "1g", "--transcoder-memory", "1g", "--workflow-memory", "512m",
            "--whisper-memory", "4g")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert (env["FFMPEG_CONTAINER_MEMORY"], env["INGEST_CPUS"], env["INGEST_MEMORY"]) == ("2g", "3", "2g")
    assert (env["INDEXER_CPUS"], env["INDEXER_MEMORY"], env["TRANSCODER_CPUS"]) == ("1", "512m", "1.5")
    assert (env["PROMETHEUS_MEMORY"], env["LOKI_MEMORY"], env["TRANSCODER_MEMORY"]) == ("1g", "1g", "1g")
    assert (env["WORKFLOW_MEMORY"], env["FFMPEG_CONTAINER_MEMORY_LARGE"]) == ("512m", "4g")
    assert env["MAM_PUBLIC_URL"].startswith("http://") and env["MAM_PUBLIC_URL"].endswith(":8000")
    assert "ressource INGEST_CPUS=3 (.env)" in r.stdout
    assert run(repo, "--no-start", "--storage-root", str(tmp_path / "st")).returncode == 0          # relance sans option
    again = env_of(root)
    assert all(again.get(k) == env.get(k) for k in RESOURCE_KEYS)


def test_ffmpeg_memory_counted_in_memory_check(repo, tmp_path):
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--ffmpeg-max", "12", "--ffmpeg-memory", "64g")
    assert r.returncode == 0 and "limites mémoire cumulées" in r.stdout and "réduisez" in r.stdout


@pytest.mark.parametrize("args,why", [
    (["--ingest-cpus", "0.3"], "--ingest-cpus : 0.5 à 16"), (["--indexer-cpus", "17"], "--indexer-cpus : 0.5 à 16"),
    (["--loki-memory", "64m"], "--loki-memory : taille entre 128m et 64g"), (["--ffmpeg-memory", "2 Go"], "taille entre"),
    (["--transcoder-memory"], "valeur manquante"), (["--nimporte-memory", "1g"], "option inconnue : --nimporte-memory"),
    (["--set", "INGEST_CPUS=3"], "utiliser l'option --ingest-cpus"),
    (["--set", "FFMPEG_CONTAINER_MEMORY=2g"], "utiliser l'option --ffmpeg-memory"),
    (["--set", "PROMETHEUS_MEMORY=1g"], "utiliser l'option --prometheus-memory"),
])
def test_resource_options_validated(repo, args, why):
    r = run(repo, "--no-start", *args)
    assert r.returncode != 0 and why in r.stdout + r.stderr, r.stdout + r.stderr
    assert not (repo[0] / ".env").exists()


def test_resources_listed_in_settings(repo):
    r = run(repo, "--settings")
    assert r.returncode == 0, r.stdout + r.stderr
    head, others = r.stdout.split("Autres variables acceptées", 1)
    for k in RESOURCE_KEYS:
        assert k in head and k not in others, k
    assert "--ingest-cpus" in head and "--ffmpeg-memory" in head


def test_resources_asked_at_launch(repo, tmp_path):
    keys = [("Modifier la capacité", "o"), ("(API_WORKERS)", ""), ("(API_MEMORY)", ""), ("(FFMPEG_MAX_CONTAINERS)", ""), ("(FFMPEG_CPUS)", ""), ("(ES_HEAP)", ""), ("(POSTGRES_MEMORY)", ""), ("(MINIO_MEMORY)", ""), ("Modifier les durées", "o")] + \
           [(f"({k})", "") for k in ("LOGS_RETENTION_DAYS", "AUDIT_RETENTION_DAYS", "JOBS_RETENTION_DAYS",
                                     "PROMETHEUS_RETENTION", "PROXY_MAX_HEIGHT")] + \
           [("Modifier les ressources", "o"), ("(FFMPEG_CONTAINER_MEMORY)", "beaucoup"), ("(FFMPEG_CONTAINER_MEMORY)", "2g"),
            ("(TRANSCODER_CPUS)", ""), ("(TRANSCODER_MEMORY)", ""), ("(INGEST_CPUS)", "3"), ("(INGEST_MEMORY)", ""),
            ("(INDEXER_CPUS)", ""), ("(INDEXER_MEMORY)", ""), ("(WORKFLOW_CPUS)", ""), ("(WORKFLOW_MEMORY)", "512m"),
            ("(GUARDIAN_CPUS)", ""), ("(GUARDIAN_MEMORY)", "300m"),
            ("(FFMPEG_CONTAINER_MEMORY_LARGE)", ""), ("(PROMETHEUS_MEMORY)", ""),
            ("Nom de l'administrateur Grafana", "admin"), ("Mot de passe de admin", PW), ("Confirmer", PW)]
    r = run_tty(repo, keys, "--no-start", "--loki-memory", "1g", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout
    assert "valeur invalide (128m à 64g" in r.stdout and "(LOKI_MEMORY)" not in r.stdout     # option : pas redemandée
    env = env_of(repo[0])
    assert (env["FFMPEG_CONTAINER_MEMORY"], env["INGEST_CPUS"], env["LOKI_MEMORY"]) == ("2g", "3", "1g")
    assert env["INDEXER_MEMORY"] == "256m" and "INGEST_MEMORY" not in env        # Entrée : inchangé / défaut du service
    assert env["WORKFLOW_MEMORY"] == "512m" and env["GUARDIAN_MEMORY"] == "300m" and env["MAM_PUBLIC_URL"].startswith("http://")


def test_whisper_gpu_memory_is_a_question(repo, tmp_path):
    """Mémoire de Whisper sur GPU : question toujours posée (jamais une option), vérifiée, retenue à la relance."""
    st = ("--no-start", "--storage-root", str(tmp_path / "st"))
    first = [("Nom de l'administrateur Grafana", "admin"), ("Mot de passe de admin", PW), ("Confirmer", PW)]
    r = run_tty(repo, [(WHISPER_QUESTION, "beaucoup"), (WHISPER_QUESTION, "2g"), *first], *st)
    assert r.returncode == 0 and "valeur invalide (128m à 64g" in r.stdout, r.stdout
    assert env_of(repo[0])["FFMPEG_CONTAINER_MEMORY_GPU"] == "2g"
    r = run_tty(repo, first, *st)                                                 # Entrée : valeur conservée
    assert r.returncode == 0 and "(FFMPEG_CONTAINER_MEMORY_GPU) [2g]" in r.stdout, r.stdout
    assert env_of(repo[0])["FFMPEG_CONTAINER_MEMORY_GPU"] == "2g"
    r = run_tty(repo, first, *st, "--no-gpu")                                     # sans GPU : pas de transcription
    assert r.returncode == 0 and WHISPER_QUESTION not in r.stdout, r.stdout
    r = run(repo, "--whisper-gpu-memory", "2g")
    assert r.returncode != 0 and "option inconnue : --whisper-gpu-memory" in r.stdout + r.stderr


def test_backup_folder_is_a_question(repo, tmp_path):
    """Dossier des sauvegardes locales de la base : demandé, vérifié, retenu à la relance."""
    q, st = BACKUP_QUESTION, ("--no-start", "--storage-root", str(tmp_path / "st"))
    first = [("Nom de l'administrateur Grafana", "admin"), ("Mot de passe de admin", PW), ("Confirmer", PW)]
    r = run_tty(repo, [(q, "BACKUP"), (q, "/mnt/Copies"), *first], *st)
    assert r.returncode == 0 and "valeur invalide" in r.stdout, r.stdout
    assert env_of(repo[0])["DB_BACKUP_HOST_ROOT"] == "/mnt/Copies"
    r = run_tty(repo, first, *st)
    assert r.returncode == 0 and "[/mnt/Copies]" in r.stdout, r.stdout
    assert env_of(repo[0])["DB_BACKUP_HOST_ROOT"] == "/mnt/Copies"


REPLICA_QUESTION = "Réplique de PostgreSQL sur le worker"


def test_database_replica_is_a_question_with_a_worker(repo, tmp_path):
    """Réplique PostgreSQL : demandée dès qu'il y a un worker, retenue à la relance, jamais une option ; les sauvegardes
    se règlent dans Paramètres."""
    root, bin_dir, _, _ = repo
    env = {**worker_env(tmp_path), "MAM_INSTALL_NPROC": "4"}
    for k, v in swarm_env(tmp_path).items():
        env.setdefault(k, v)
    path = env.pop("PATH")
    args = ("--worker", "mam@192.168.1.83", "--no-https", "--no-build", "--no-start", "--storage-root", "/srv/mam/storages")

    def go(answer):
        r = run_tty(repo, [(REPLICA_QUESTION, answer), ("nouveau nom ou mot de passe", "n")],
                    *args, PATH=f"{bin_dir}:{path}", **env)
        assert REPLICA_QUESTION in r.stdout and r.returncode == 0, r.stdout[-1500:]
        return r.stdout, override_of(root).get("POSTGRES_REPLICA")
    assert go("n")[1] == "off"
    out, value = go("")
    assert "(Entrée : n)" in out.split(REPLICA_QUESTION, 1)[1][:120] and value == "off"          # choix précédent proposé
    assert go("o")[1] == "auto"
    r = run(repo, "--set", "POSTGRES_REPLICA=off", "--yes")
    assert r.returncode != 0 and "demandé au lancement" in r.stdout + r.stderr


def test_swarm_resources_beat_local_env_and_survive_rerun(repo, tmp_path):
    """Swarm : ressources et capacité dans les réglages du cluster (lus après local.env, qui fixe
    FFMPEG_CONTAINER_MEMORY=768m) ; une relance sans option les conserve ; une valeur trafiquée n'est jamais recopiée."""
    root = repo[0]
    base = ("--swarm", "--yes", "--storage-root", str(tmp_path / "st"))
    r = run_swarm(repo, tmp_path, *base, "--api-workers", "6", "--api-memory", "3584m", "--es-heap", "2g", "--pg-memory", "4g",
                  "--minio-memory", "2g", "--ffmpeg-max", "8", "--ffmpeg-cpus", "1", "--replicas", "1",
                  "--ffmpeg-memory", "2g", "--ingest-cpus", "3", "--ingest-memory", "2g", "--loki-memory", "1g")
    assert r.returncode == 0, r.stdout + r.stderr
    first = override_of(root)
    assert (first["FFMPEG_CONTAINER_MEMORY"], first["INGEST_CPUS"], first["INGEST_MEMORY"]) == ("2g", "3", "2g")
    load = ["bash", "-c", "source <(sed -n '/^load_env()/,/^}/p' scripts/swarm.sh); images() { :; }; "
            "die() { echo \"$*\"; exit 1; }; SWARM_DIR=deploy/swarm; load_env local; "
            "echo $FFMPEG_CONTAINER_MEMORY $INGEST_CPUS $LOKI_MEMORY $API_WORKERS $FFMPEG_CONTAINER_CPUS"]
    out = subprocess.run(load, cwd=root, capture_output=True, text=True)
    assert out.stdout.strip() == "2g 3 1g 6 1", out.stdout + out.stderr
    # relance sans aucune option de capacité : tout est conservé
    r = run_swarm(repo, tmp_path, *base)
    assert r.returncode == 0, r.stdout + r.stderr
    again = override_of(root)
    for k in ("API_WORKERS", "API_MEMORY", "API_REPLICAS", "FFMPEG_MAX_CONTAINERS", "FFMPEG_CONTAINER_CPUS", "ES_JAVA_OPTS",
              "ES_MEMORY", "POSTGRES_MEMORY", "POSTGRES_SHARED_BUFFERS", "MINIO_MEMORY", "FFMPEG_CONTAINER_MEMORY",
              "INGEST_CPUS", "INGEST_MEMORY", "LOKI_MEMORY"):
        assert again[k] == first[k], k
    # une option l'emporte, le reste est conservé ; une valeur trafiquée est ignorée
    ov = root / "deploy/swarm/local.override.env"
    ov.write_text(ov.read_text().replace("INGEST_MEMORY=2g", "INGEST_MEMORY=$(touch pwned)"))
    r = run_swarm(repo, tmp_path, *base, "--ingest-cpus", "4")
    assert r.returncode == 0, r.stdout + r.stderr
    last = override_of(root)
    assert last["INGEST_CPUS"] == "4" and last["API_WORKERS"] == "6" and "INGEST_MEMORY" not in last
    assert not (root / "pwned").exists()


def test_ffmpeg_max_accepts_twenty_four(repo, tmp_path):
    r = run(repo, "--no-start", "--ffmpeg-max", "24", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert env_of(repo[0])["FFMPEG_MAX_CONTAINERS"] == "24"


# --- Ingest MXL sous Swarm ------------------------------------------------------------------------------------------

def override_of(root):
    return dict(l.split("=", 1) for l in (root / "deploy/swarm/local.override.env").read_text().splitlines()
                if "=" in l and not l.startswith("#"))


def test_swarm_mxl_enabled_by_default_on_a_single_node(repo, tmp_path):
    """Un nœud : MXL activé comme en Compose (domaine par défaut), image media-mxl construite, surcouche
    stack.mxl.yml déployée, domaine créé et recréé à chaque démarrage (règle systemd-tmpfiles au nom de root)."""
    root, _, _, log = repo
    (tmp_path / "tmpfiles.d").mkdir()
    dom = tmp_path / "shm" / "mxl"
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    ov = override_of(root)
    assert ov["MXL_DOMAIN"] == str(dom) and ov["MAM_INSTALL_MXL"] == ""          # défaut, non figé
    calls = log.read_text()
    assert "build --target media-mxl -t mam-media-mxl:" in calls
    assert "-c deploy/swarm/stack.mxl.yml" in calls
    assert dom.is_dir()
    assert (tmp_path / "tmpfiles.d" / "mam-mxl.conf").read_text() == f"d {dom} 0755 root root -\n"
    assert "MXL oui" in r.stdout


def test_swarm_no_mxl_is_remembered(repo, tmp_path):
    root, _, _, log = repo
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--no-mxl", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    ov = override_of(root)
    assert "MXL_DOMAIN" not in ov and ov["MAM_INSTALL_MXL"] == "off"
    assert "media-mxl" not in log.read_text() and "stack.mxl.yml" not in log.read_text()
    log.write_text("")
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--storage-root", str(tmp_path / "st"))   # relance : mémorisé
    assert r.returncode == 0 and "MXL_DOMAIN" not in override_of(root) and "stack.mxl.yml" not in log.read_text()


def test_swarm_mxl_choice_taken_from_compose_env_when_migrating(repo, tmp_path):
    """Migration depuis Compose : un domaine MXL choisi dans le .env Compose est repris par la pile Swarm."""
    root, _, _, _ = repo
    dom = tmp_path / "autre-mxl"
    (root / ".env").write_text(f"MAM_INSTALL_MXL={dom}\n")
    r = run_swarm(repo, tmp_path, "--swarm", "--yes", "--no-start", "--no-build", "--storage-root", str(tmp_path / "st"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert override_of(root)["MXL_DOMAIN"] == str(dom)


def test_swarm_mxl_on_the_ingest_worker(repo, tmp_path):
    """Ingest sur un worker : MXL activé ; domaine et règle de redémarrage créés sur ce worker (par SSH), image MXL
    copiée sur lui seul ; l'api lit le catalogue publié par l'ingest."""
    root, _, _, log = repo
    (tmp_path / "tmpfiles.d").mkdir()
    dom = tmp_path / "shm" / "mxl"
    r = run_swarm(repo, tmp_path, "--worker", "mam@192.168.1.83", "--worker", "mam@192.168.1.84", "--yes",
                  "--storage-root", "/srv/mam/storages", FAKE_INGEST_NODE="worker1", **worker_env(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert override_of(root)["MXL_DOMAIN"] == str(dom)
    assert "MXL oui" in r.stdout and "mam@192.168.1.83, où doivent tourner les applications MXL" in r.stdout
    calls = log.read_text()
    assert "ssh-cmd mam@192.168.1.83 test -d" in calls and f"mkdir -p '{dom}'" in calls      # sur le worker de l'ingest
    assert f"ssh-cmd mam@192.168.1.84 test -d '{dom}'" not in calls
    assert (tmp_path / "tmpfiles.d" / "mam-mxl.conf").read_text() == f"d {dom} 0755 root root -\n"
    mxl_checks = [l for l in calls.splitlines() if l.startswith("ssh-cmd") and "image inspect" in l and "mam-media-mxl" in l]
    assert mxl_checks and all(l.startswith("ssh-cmd mam@192.168.1.83 ") for l in mxl_checks)   # worker de l'ingest seul
    assert "-c deploy/swarm/stack.mxl.yml" in calls


def test_swarm_deploy_refuses_mxl_when_ingest_node_is_unreachable(repo, tmp_path):
    """Nœud de l'ingest hors de MAM_WORKERS (aucun accès SSH) : refus explicite, rien n'est déployé."""
    root, bin_dir, _, log = repo
    (root / "deploy/swarm/mam.env").write_text("")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_LOG": str(log), "FAKE_STATE": str(tmp_path / "state"),
           "MAM_TAG": "t", "MXL_DOMAIN": str(tmp_path / "shm" / "mxl"), "MAM_TMPFILES_DIR": str(tmp_path / "tmpfiles.d"),
           "FAKE_INGEST_NODE": "autre-noeud", "MAM_STORAGE_ROOT": str(tmp_path / "st")}
    r = subprocess.run(["bash", "scripts/swarm.sh", "deploy", "local"], cwd=root, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "« autre-noeud » absent de MAM_WORKERS" in r.stderr
    assert "stack deploy" not in log.read_text()


def test_minio_dir_and_max_size_written_and_kept(repo, tmp_path):
    root = repo[0]
    media = tmp_path / "disque2" / "theia-minio"
    r = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--minio-dir", str(media), "--minio-max-size", "2T")
    assert r.returncode == 0, r.stdout + r.stderr
    env = env_of(root)
    assert env["MINIO_DATA_DIR"] == str(media) and env["MINIO_MAX_SIZE"] == "2t" and media.is_dir()
    assert f"médias MinIO : {media}" in r.stdout and "espace maximal des médias : 2t" in r.stdout
    again = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"))             # relance : choix conservés
    assert again.returncode == 0 and env_of(root)["MINIO_DATA_DIR"] == str(media) and env_of(root)["MINIO_MAX_SIZE"] == "2t"
    if REAL_DOCKER:                                                                     # dossier de l'hôte monté par MinIO
        cfg = subprocess.run([REAL_DOCKER, "compose", "config"], cwd=root, capture_output=True, text=True)
        if cfg.returncode == 0:
            vols = yaml.safe_load(cfg.stdout)["services"]["minio"]["volumes"]
            assert vols[0]["type"] == "bind" and vols[0]["source"] == str(media)
    back = run(repo, "--no-start", "--storage-root", str(tmp_path / "st"), "--minio-dir", "docker")
    assert back.returncode == 0 and env_of(root)["MINIO_DATA_DIR"] == ""


def test_separate_disk_detected_and_suggested_without_moving_anything(repo, tmp_path):
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"),
            MAM_INSTALL_DISKS=f"/mnt/medias|{600 * 1024 ** 3}|sdb|xfs")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "disque séparé détecté : /mnt/medias (600 Go libres, disque sdb)" in r.stdout
    assert "--minio-dir /mnt/medias/theia-minio" in r.stdout
    assert env_of(repo[0])["MINIO_DATA_DIR"] == ""                                      # --yes : jamais déplacé d'office
    assert "sans limite d'espace" in r.stdout


@pytest.mark.parametrize("args,why", [(["--minio-max-size", "3x"], "taille attendue"),
                                      (["--minio-dir", "relatif/x"], "chemin absolu"),
                                      (["--set", "MINIO_MAX_SIZE=1t"], "utiliser l'option --minio-max-size")])
def test_minio_options_refused(repo, args, why):
    r = run(repo, "--no-start", *args)
    assert r.returncode != 0 and why in r.stdout + r.stderr, r.stdout + r.stderr


def test_moving_media_copies_existing_files_and_keeps_the_old_place(repo, tmp_path):
    root = repo[0]
    old, new = tmp_path / "a" / "minio", tmp_path / "b" / "minio"
    assert run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"), "--minio-dir", str(old)).returncode == 0
    (old / "media" / "originals").mkdir(parents=True)
    (old / "media" / "originals" / "x").write_bytes(b"video" * 1000)
    (old / ".minio.sys").mkdir()
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"), "--minio-dir", str(new))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (new / "media" / "originals" / "x").read_bytes() == b"video" * 1000 and (new / ".minio.sys").is_dir()
    assert (old / "media" / "originals" / "x").exists()                                 # ancien emplacement conservé
    assert "médias copiés vers" in r.stdout and env_of(root)["MINIO_DATA_DIR"] == str(new)
    assert "compose stop minio" in repo[3].read_text()                                  # MinIO arrêté pendant la copie
    (tmp_path / "c").mkdir(); (tmp_path / "c" / "autre").write_text("x")              # destination non vide : refus
    r = run(repo, "--no-start", "--yes", "--storage-root", str(tmp_path / "st"), "--minio-dir", str(tmp_path / "c"))
    assert r.returncode != 0 and "n'est pas vide" in r.stdout + r.stderr


def test_separate_disk_chosen_and_max_size_asked_in_terminal(repo, tmp_path):
    """Lancement dans un terminal : disque séparé proposé (numéro), puis espace maximal demandé (proposition : 90 % de
    l'espace libre) ; réponse invalide redemandée."""
    root = repo[0]
    mnt = tmp_path / "disque2"
    mnt.mkdir()
    keys = [("numéro, ou Entrée pour le volume Docker", "1"), ("Espace maximal des médias", "beaucoup"),
            ("Espace maximal des médias", "300G"), ("Nom de l'administrateur Grafana", ""),
            ("Mot de passe de admin", PW), ("Confirmer", PW)]
    r = run_tty(repo, keys, "--no-start", "--storage-root", str(tmp_path / "st"),
                MAM_INSTALL_DISKS=f"{mnt}|{800 * 1024 ** 3}|sdb|ext4")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert f"1) {mnt}" in out and "800 Go libres" in out and "valeur invalide" in out
    env = env_of(root)
    assert env["MINIO_DATA_DIR"] == f"{mnt}/theia-minio" and env["MINIO_MAX_SIZE"] == "300g"
    assert (mnt / "theia-minio").is_dir()


def test_swarm_traefik_dashboard_credentials(repo, tmp_path):
    """Production : utilisateur et mot de passe du tableau de bord Traefik choisis à l'installation (comme Grafana),
    mot de passe jamais affiché ni en argument ; conservés ensuite, remplacés avec --reset-traefik-credentials."""
    root, bin_dir, _, log = repo
    pw_file = tmp_path / "tf-pass"
    pw_file.write_text("Traefik-Secret-42\n")
    base = ("--swarm", "--yes", "--storage-root", str(tmp_path / "st"), "--no-build", "--https", "theia.invalid")
    r = run_swarm(repo, tmp_path, *base, "--traefik-user", "ops", "--traefik-password-file", str(pw_file), FAKE_NO_TF_SECRET="1")
    assert r.returncode == 0, r.stdout + r.stderr
    secret = root / "secrets/traefik_dashboard_password"
    assert secret.read_text() == "Traefik-Secret-42" and oct(secret.stat().st_mode & 0o777) == "0o600"
    override = (root / "deploy/swarm/prod.override.env").read_text()
    assert "TRAEFIK_DASHBOARD_USER=ops\n" in override and "MAM_SECRET_TRAEFIK_USERS=mam_traefik_users_" in override
    calls = log.read_text()
    assert "Traefik-Secret-42" not in r.stdout + r.stderr + calls
    assert "secret create --label mam=true --label mam.traefik.users=true mam_traefik_users_" in calls
    assert calls.index("mam_traefik_users_") < calls.index("stack deploy")           # avant le déploiement
    assert "utilisateur « ops »" in r.stdout
    # Relance : identifiants conservés (pas de nouveau secret).
    log.write_text("")
    r = run_swarm(repo, tmp_path, *base)
    assert r.returncode == 0 and "tableau de bord Traefik « ops » conservé" in r.stdout, r.stdout + r.stderr
    assert "secret create --label mam=true --label mam.traefik.users" not in log.read_text()
    assert secret.read_text() == "Traefik-Secret-42"
    # Remplacement sans terminal : mot de passe aléatoire, nom conservé.
    r = run_swarm(repo, tmp_path, *base, "--reset-traefik-credentials")
    assert r.returncode == 0, r.stdout + r.stderr
    assert secret.read_text() != "Traefik-Secret-42" and len(secret.read_text()) >= 24
    assert "TRAEFIK_DASHBOARD_USER=ops\n" in (root / "deploy/swarm/prod.override.env").read_text()
    assert run(repo, "--swarm", "--traefik-user", "a b").returncode != 0


def test_swarm_traefik_credentials_asked_in_terminal(repo, tmp_path):
    """Interactif, première production : nom et mot de passe (masqué, confirmé) demandés pour le tableau de bord."""
    root, bin_dir, _, log = repo
    env = swarm_env(tmp_path)
    path = env.pop("PATH")
    keys = [("Choix [1/2]", "2"), ("Nom DNS de Theia", "theia.invalid"), ("Garder aussi l'accès par adresse IP", "n"),
            ("nouveau nom ou mot de passe", "n"),
            ("Nom de l'utilisateur du tableau de bord Traefik [admin]", "supervision"),
            ("Mot de passe de supervision", "court"), ("Mot de passe de supervision", "Tableau-De-Bord-1"),
            ("Confirmer le mot de passe", "Tableau-De-Bord-1")]
    r = run_tty(repo, keys, "--swarm", "--no-build", "--storage-root", str(tmp_path / "st"),
                PATH=f"{bin_dir}:{path}", FAKE_NO_TF_SECRET="1", **env)
    assert r.returncode == 0, r.stdout
    assert (root / "secrets/traefik_dashboard_password").read_text() == "Tableau-De-Bord-1"
    assert "Tableau-De-Bord-1" not in r.stdout and "12 à 128 caractères" in r.stdout
    assert "TRAEFIK_DASHBOARD_USER=supervision\n" in (root / "deploy/swarm/prod.override.env").read_text()
