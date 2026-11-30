"""scripts/install.sh : prérequis, .env (secrets aléatoires, jamais réécrit), override des ports, idempotence.

Exécuté dans une copie du dépôt avec un faux « docker » (aucun démon requis) ; la configuration Compose produite
est validée par le vrai `docker compose config` quand le binaire est disponible.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
REAL_DOCKER = shutil.which("docker")
FILES = ["scripts/install.sh", "docker-compose.yml", "docker-compose.logs.yml",
         "docker-compose.monitoring.yml", ".env.example", "Dockerfile"]

FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *Runtimes*) if [ -f "$FAKE_STATE/runtime" ]; then echo '{"nvidia":{},"runc":{}}'; else echo '{"runc":{}}'; fi; exit 0 ;;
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
    for d in ("deploy/logs", "deploy/monitoring"):
        shutil.copytree(REPO / d, root / d, ignore=shutil.ignore_patterns("__pycache__"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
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
           "MAM_INSTALL_SYSFS_PCI": str(tmp / "pci"), "MAM_INSTALL_OS_RELEASE": str(tmp / "os-release"), **env_extra}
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
                                   "docker-compose.override.yml")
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
    (["--ffmpeg-max", "9"], "1 à 8"), (["--consoles-bind", "0.0.0.0;x"], "--consoles-bind"), (["--api-port", "70000"], "port"), (["--api-bind", "a;b"], "IPv4"),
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
                                   "docker-compose.override.yml")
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
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.override.yml"   # --no-logs ⇒ sans supervision
    assert env["API_DOCS_ENABLED"] == "false" and env["FFMPEG_NVENC"] == "off" and env["MAM_INSTALL_GPU"] == "off"
    assert "grafana" not in (root / "docker-compose.override.yml").read_text()
    assert run(repo, "--no-start").returncode == 0
    assert env_of(root) == env, "réexécution sans option : choix précédents conservés"
    assert run(repo, "--no-start", "--with-logs", "--with-swagger", "--with-gpu").returncode == 0
    env = env_of(root)
    assert env["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.logs.yml:docker-compose.override.yml"
    assert env["API_DOCS_ENABLED"] == "true" and env["FFMPEG_NVENC"] == "auto"


def test_no_monitoring_keeps_logs(repo, tmp_path):
    assert run(repo, "--no-start", "--no-monitoring", "--storage-root", str(tmp_path / "st")).returncode == 0
    assert env_of(repo[0])["COMPOSE_FILE"] == "docker-compose.yml:docker-compose.logs.yml:docker-compose.override.yml"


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
    assert env_of(repo[0])["FFMPEG_NVENC"] == "off"


def test_check_reports_gpu_without_changes(repo):
    calls = gpu_env(repo)
    r = run(repo, "--check", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "NVIDIA RTX A2000" in r.stdout and "sera installé" in r.stdout
    assert sudo_calls(calls) == "" and not (repo[0] / ".env").exists()
