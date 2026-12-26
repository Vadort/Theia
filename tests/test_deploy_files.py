"""Fichiers de déploiement : pile Docker Swarm (deploy/swarm, cible de production) et Compose (développement local).

Contrôles statiques (le rendu complet par `docker stack config` est fait par scripts/swarm.sh render, et vérifié
sur un hôte Docker quand la CLI est présente) : placement des services à volume local, ressources, redémarrage,
mises à jour, secrets jamais en clair, socket Docker réservé au lanceur FFmpeg, limite de 8 transcodages,
ports publiés, cohérence avec le script d'exploitation."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SWARM = ROOT / "deploy/swarm"
STACK_FILES = ["stack.yml", "stack.logs.yml", "stack.monitoring.yml", "stack.local.yml", "stack.local.observability.yml",
               "stack.prod.yml", "stack.prod.observability.yml", "stack.prod.ip.yml"]
STATEFUL = {"postgres", "redis", "minio", "elasticsearch", "prometheus", "alertmanager", "grafana"}
INGEST_NODE = ("transcoder", "ingest")                         # ingest SRT et proxys en direct : un nœud (premier worker)
APP_NODE = ("api", "indexer", "search-sync")                   # interactif et léger : manager à deux nœuds
SECRET_KEY = re.compile(r"PASS|SECRET|TOKEN|ENCRYPTION|DATABASE_URL|ACCESS_KEY", re.I)


def load(name: str) -> dict:
    return yaml.safe_load((SWARM / name).read_text())


def merged_services() -> dict:
    """Fusion simple des surcouches (clés de premier niveau de chaque service), comme `docker stack deploy`."""
    out: dict = {}
    for name in STACK_FILES:
        for svc, spec in (load(name).get("services") or {}).items():
            base = out.setdefault(svc, {})
            for key, value in spec.items():
                if isinstance(value, dict) and isinstance(base.get(key), dict):
                    base[key] = {**base[key], **value}
                elif key == "secrets":                     # Docker ajoute les secrets d'une surcouche à ceux de la pile
                    base[key] = [*base.get(key, []), *value]
                else:
                    base[key] = value
    return out


def all_declared(kind: str) -> dict:
    out = {}
    for name in STACK_FILES:
        out.update(load(name).get(kind) or {})
    return out


# --- Swarm ------------------------------------------------------------------------------------------------

def test_no_compose_only_keys_and_images_pinned():
    for name in [*STACK_FILES, "stack.mxl.yml", "stack.aspera.yml"]:
        for svc, spec in (load(name).get("services") or {}).items():
            for key in ("build", "depends_on", "container_name", "privileged", "cap_add", "security_opt", "devices",
                        "mem_limit", "cpus", "restart", "pid", "group_add"):
                assert key not in spec, f"{name} : {svc}.{key} ignoré ou refusé par Swarm"
            image = spec.get("image")
            if image:
                assert image.startswith("${MAM_IMAGE_") or re.search(r"(:[\w.-]+|@sha256:[0-9a-f]{64})$", image), (svc, image)
                assert not image.endswith(":latest"), (svc, image)


def test_every_service_has_restart_policy_and_resource_limits():
    for svc, spec in merged_services().items():
        if "image" not in spec:
            continue
        deploy = spec.get("deploy", {})
        assert deploy.get("restart_policy", {}).get("condition") == "any", svc
        limits = deploy.get("resources", {}).get("limits", {})
        assert limits.get("memory") and limits.get("cpus"), f"{svc} : limites CPU et mémoire requises"


def test_local_volumes_are_pinned_and_stateful_services_never_overlap():
    named = set(all_declared("volumes"))
    for svc, spec in merged_services().items():
        deploy = spec.get("deploy", {})
        vols = [v.split(":")[0] for v in spec.get("volumes", []) if isinstance(v, str)]
        if any(v in named for v in vols) and deploy.get("mode") != "global":
            assert deploy.get("placement", {}).get("constraints"), f"{svc} : volume local sans contrainte de placement"
        if svc in STATEFUL:
            assert deploy["update_config"]["order"] == "stop-first", svc
    services = merged_services()
    for svc in ("indexer", "search-sync", "transcoder"):
        assert services[svc]["deploy"]["update_config"]["order"] == "start-first", svc
    # API : sans coupure en commun ; en local, port publié en mode host (un seul conteneur peut l'ouvrir) → stop-first.
    assert load("stack.yml")["services"]["api"]["deploy"]["update_config"]["order"] == "start-first"
    assert load("stack.local.yml")["services"]["api"]["deploy"]["update_config"]["order"] == "stop-first"
    for svc in INGEST_NODE:
        assert services[svc]["deploy"]["placement"]["constraints"] == ["node.labels.mam.ingest == true"], svc
    # Un couple lanceur + transcoder sur chaque nœud media ; transcoder-extra : nœuds media sans ingest.
    assert services["ffmpeg-launcher"]["deploy"]["mode"] == "global"
    assert services["ffmpeg-launcher"]["deploy"]["placement"]["constraints"] == ["node.labels.mam.media == true"]
    extra = services["transcoder-extra"]
    assert extra["deploy"]["mode"] == "global" and extra["deploy"]["placement"]["constraints"] == [
        "node.labels.mam.media == true", "node.labels.mam.ingest != true"]
    assert extra["environment"]["TRANSCODER_LIVE"] == "0" and services["transcoder"]["environment"]["TRANSCODER_LIVE"] == "1"
    for svc in ("transcoder", "transcoder-extra"):                       # le lanceur de SON nœud, jamais un autre
        env = services[svc]["environment"]
        assert env["LAUNCHER_URL"] == "unix:///run/mam-launcher/launcher.sock" and env["MAM_NODE"] == "{{.Node.Hostname}}"
        assert "launchersock:/run/mam-launcher" in services[svc]["volumes"]
    assert services["ffmpeg-launcher"]["environment"]["LAUNCHER_SOCKET"] == "/run/mam-launcher/launcher.sock"
    assert "launchersock:/run/mam-launcher" in services["ffmpeg-launcher"]["volumes"]
    for svc in APP_NODE:
        assert services[svc]["deploy"]["placement"]["constraints"] == ["node.labels.mam.app == true"], svc
    for svc in ("postgres", "redis", "minio", "elasticsearch"):
        assert services[svc]["deploy"]["placement"]["constraints"] == ["node.labels.mam.data == true"], svc


def test_secrets_never_in_clear_and_all_external():
    secrets = all_declared("secrets")
    assert secrets and all(s["external"] is True and s["name"].startswith("${MAM_SECRET_") for s in secrets.values())
    for svc, spec in merged_services().items():
        env = spec.get("environment") or {}
        for key, value in env.items():
            if SECRET_KEY.search(key) and not key.endswith("_FILE") and key != "DATA_SOURCE_PASS_FILE":
                pytest.fail(f"{svc} : {key} en clair dans la pile")
            if key.endswith("_FILE") and str(value).startswith("/run/secrets/"):
                mounted = [x if isinstance(x, str) else x.get("target", x["source"]) for x in spec.get("secrets", [])]
                assert str(value).rsplit("/", 1)[1] in mounted, f"{svc} : {key} sans secret monté"
        for s in spec.get("secrets", []):
            name = s if isinstance(s, str) else s["source"]
            assert name in secrets, f"{svc} : secret {name} non déclaré"
    secret_vars = set(re.findall(r"\w+:([A-Z0-9_]+)", (ROOT / "scripts/swarm.sh").read_text().split("SECRETS=(", 1)[1].split(")", 1)[0]))
    assert {"DATABASE_URL", "S3_SECRET_KEY", "ES_PASSWORD", "LAUNCHER_TOKEN"} <= secret_vars
    for env in ("mam.env.example", "local.env", "production.env.example"):
        for line in (SWARM / env).read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                assert line.split("=")[0] not in secret_vars, f"{env} : {line}"


def test_script_creates_every_external_secret():
    script = (ROOT / "scripts/swarm.sh").read_text()
    declared = {s["name"].split(":-")[1].rstrip("}") for s in all_declared("secrets").values()}
    created = {f"mam_{n}" for n in re.findall(r"(\w+):[A-Z_]+", script.split("SECRETS=(", 1)[1].split(")", 1)[0])}
    created |= {"mam_tls_cert", "mam_tls_key"} if "cmd_tls" in script else set()   # fournis par l'exploitant
    created |= {"mam_traefik_users"} if "ensure_dashboard" in script else set()   # créé par « deploy prod »
    assert declared <= created, declared - created


def test_docker_socket_writable_only_by_the_ffmpeg_launcher():
    for svc, spec in merged_services().items():
        for v in spec.get("volumes", []):
            if isinstance(v, str) and v.startswith(("/var/run/docker.sock", "/var/run:")):
                assert svc == "ffmpeg-launcher" or v.endswith(":ro"), f"{svc} : socket Docker en écriture"
    launcher = merged_services()["ffmpeg-launcher"]
    assert launcher["deploy"]["mode"] == "global" and launcher["user"].startswith("10001:")   # un par nœud media


def test_local_database_backups_go_to_a_host_folder_next_to_the_database():
    import yaml
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    # Swarm : à côté de la base principale (nœud data), jamais dans les transcoders ; Compose : une seule machine.
    for spec, holder in ((load("stack.yml"), "db-backup"), (compose, "transcoder")):
        mounts = {n: v for n, svc in spec["services"].items() for v in svc.get("volumes", [])
                  if isinstance(v, dict) and v["target"] == "/DB_PGSQL"}
        assert set(mounts) - {"db-backup-init"} == {holder}
        assert {v["source"] for v in mounts.values()} == {"${DB_BACKUP_HOST_ROOT:-/srv/DB_PGSQL}"}
    assert compose["services"]["transcoder"]["depends_on"]["db-backup-init"] == {"condition": "service_completed_successfully"}
    assert "ensure_storage_roots; ensure_backup_root" in (ROOT / "scripts/swarm.sh").read_text()
    services = load("stack.yml")["services"]
    assert services["db-backup"]["deploy"]["placement"] == services["postgres"]["deploy"]["placement"]
    assert all(services[t]["environment"]["DB_BACKUP_LOCAL"] == "0" for t in ("transcoder", "transcoder-extra"))
    assert "DB_BACKUP_LOCAL" not in compose["services"]["transcoder"].get("environment", {})


def test_ffmpeg_limit_never_above_8_and_shared_volumes_named():
    stack = load("stack.yml")
    launcher = stack["services"]["ffmpeg-launcher"]["environment"]
    assert launcher["FFMPEG_MAX_CONTAINERS"] == "${FFMPEG_MAX_CONTAINERS:-4}"
    for env in ("local.env", "production.env.example"):
        value = int(re.search(r"^FFMPEG_MAX_CONTAINERS=(\d+)", (SWARM / env).read_text(), re.M).group(1))
        assert 1 <= value <= 8, env
    assert stack["volumes"]["ffmpegwork"]["name"] == launcher["FFMPEG_WORK_VOLUME"]
    assert stack["volumes"]["ingestwork"]["name"] == launcher["FFMPEG_INPUT_VOLUME"]
    assert stack["services"]["transcoder"]["environment"]["FFMPEG_RUNNER"] == "docker"


def test_published_ports():
    """Commun : seuls l'ingest (SRT en UDP, RTMP en TCP) et le lien MOS (TCP) publient, en mode host. Local : API (et Grafana). Prod : Traefik seul (80/443)."""
    for name in ("stack.yml", "stack.logs.yml", "stack.monitoring.yml"):
        for svc, spec in load(name)["services"].items():
            if svc not in ("ingest", "mos-gateway"):
                assert "ports" not in spec, f"{name} : {svc}"
    ingest = load("stack.yml")["services"]["ingest"]["ports"]
    assert {(p["published"], p["protocol"], p["mode"]) for p in ingest} == (
        {(p, "udp", "host") for p in range(9000, 9004)} | {(p, "tcp", "host") for p in range(1935, 1939)})
    link = load("stack.yml")["services"]["mos-gateway"]["ports"]                # mode host : l'adresse de la rédaction est vérifiée
    assert {(p["published"], p["protocol"], p["mode"]) for p in link} == {(10540, "tcp", "host"), (10541, "tcp", "host")}
    assert set(load("stack.local.yml")["services"]) == {"api"}
    obs = load("stack.local.observability.yml")["services"]
    assert set(obs) == {"grafana", "api"} and "ports" not in obs["api"]          # api : adresse de Grafana (Outils)
    assert [(p["target"], p["mode"]) for p in obs["grafana"]["ports"]] == [(3000, "host")]
    prod = load("stack.prod.yml")["services"]
    assert {(p["published"]) for p in prod["traefik"]["ports"]} == {80, 443} and "ports" not in prod["api"]
    assert prod["api"]["deploy"]["labels"]["traefik.enable"] == "true"
    assert prod["api"]["deploy"]["labels"]["traefik.http.routers.mam.rule"].startswith("${MAM_ROUTER_RULE:?")
    # Grafana par adresse IP : port 3000 publié seulement par la surcouche IP (MAM_HOST_IPS)
    ipo = load("stack.prod.ip.yml")["services"]
    assert ipo["traefik"] == {"ports": [{"target": p, "published": p, "protocol": "tcp", "mode": "host"} for p in (3000, 8443)]}
    assert ipo["api"]["environment"] == {"GRAFANA_IP_PORT": "3000", "TRAEFIK_IP_PORT": "8443"}
    cmd = prod["traefik"]["command"]
    assert "--entrypoints.grafana-ip.address=:3000" in cmd and "--entrypoints.traefik-ip.address=:8443" in cmd
    # Tableau de bord : jamais « insecure », toujours derrière le mot de passe
    assert "--api.dashboard=true" in cmd and not any("insecure" in c for c in cmd)
    labels = prod["traefik"]["deploy"]["labels"]
    for r in ("dashboard", "dashboard-ip"):
        assert labels[f"traefik.http.routers.{r}.service"] == "api@internal"
        assert "dashboard-auth" in labels[f"traefik.http.routers.{r}.middlewares"]
    assert labels["traefik.http.middlewares.dashboard-auth.basicauth.usersfile"] == "/run/secrets/traefik_users"
    assert "traefik_users" in prod["traefik"]["secrets"]
    net = load("stack.prod.yml")["networks"]["backend"]
    subnet = "${MAM_BACKEND_SUBNET:-10.231.0.0/16}"
    assert net == {**load("stack.yml")["networks"]["backend"], "driver_opts": {"encrypted": "true"},
                   "ipam": {"config": [{"subnet": subnet}]}}


def test_forwarded_headers_trusted_only_from_proxy():
    """X-Forwarded-For : jamais « * » (IP du client falsifiable : limite de connexion par IP, journal d'audit)."""
    api = load("stack.yml")["services"]["api"]
    assert "forwarded-allow-ips='*'" not in api["command"] and "forwarded-allow-ips=*" not in api["command"]
    assert "--forwarded-allow-ips=$${FORWARDED_ALLOW_IPS:-127.0.0.1}" in api["command"]
    assert load("stack.prod.yml")["services"]["api"]["environment"]["FORWARDED_ALLOW_IPS"] == "${MAM_BACKEND_SUBNET:-10.231.0.0/16}"
    # local : sans proxy, l'API doit voir la vraie adresse du client (le maillage de routage la remplace)
    assert [p["mode"] for p in load("stack.local.yml")["services"]["api"]["ports"]] == ["host"]


def test_configs_point_to_existing_files():
    for name in STACK_FILES:
        for key, cfg in (load(name).get("configs") or {}).items():
            path = cfg["file"]
            if path.startswith("${"):
                path = path.split(":-", 1)[1].rstrip("}")
            assert (SWARM / path).is_file(), f"{name} : config {key} → {path}"
            assert "${MAM_CONFIG_VERSION" in cfg["name"], f"{name} : config {key} sans version (immuable)"


def test_storage_mounter_runs_outside_swarm_on_each_node():
    """Un service de montage par nœud (Compose) : principal (alias storage-mounter, joint par l'API) sur le manager,
    secondaire (alias propre, identifiants obtenus du principal avec le jeton commun) sur le worker."""
    node = yaml.safe_load((SWARM / "node/storage-mounter.yml").read_text())
    # Nom de service ≠ alias : Compose ajoute le nom du service comme alias réseau ; « storage-mounter » sur chaque nœud
    # répartissait les identifiants de l'API entre principal et worker (constaté sur un Swarm réel à deux nœuds).
    assert list(node["services"]) == ["mounter"]
    m = node["services"]["mounter"]
    assert m["container_name"] == "mam-storage-mounter-1"
    assert set(m["cap_add"]) == {"SYS_ADMIN", "DAC_READ_SEARCH"} and m["security_opt"] == ["apparmor:unconfined"]
    assert node["networks"]["backend"] == {"name": "mam-backend", "external": True}
    assert m["networks"]["backend"]["aliases"] == ["${MOUNTER_ALIAS:-storage-mounter}"]
    assert m["environment"]["MOUNTER_PRIMARY"] == "${MOUNTER_PRIMARY:-1}"                 # un seul nœud : principal
    assert m["environment"]["MOUNTER_PEER_URL"] == "http://storage-mounter:8091"
    assert "mounter_peer_token" in m["secrets"] and "MOUNTER_PEER_TOKEN" not in m["environment"]
    # Jeton commun aux services de montage : jamais un secret Swarm, jamais transmis à l'API ni aux workers de la pile.
    assert "mounter_peer_token" not in (load("stack.yml").get("secrets") or {})
    script = (ROOT / "scripts/swarm.sh").read_text()
    assert 'MOUNTER_PRIMARY=0 MOUNTER_ROLE=$(node_role "$name")' in script and "MOUNTER_PRIMARY=1" in script
    assert script.count("up -d --remove-orphans") >= 2                     # ancien service « storage-mounter » retiré
    assert load("stack.yml")["networks"]["backend"]["attachable"] is True
    assert any(v.get("bind", {}).get("propagation") == "rshared" for v in m["volumes"] if isinstance(v, dict))
    for svc in ("api", "indexer", "transcoder", "ingest"):
        binds = [v for v in load("stack.yml")["services"][svc]["volumes"] if isinstance(v, dict) and v["target"] == "/storages"]
        assert binds and binds[0]["bind"]["propagation"] == "rslave", svc


def test_swarm_script_syntax():
    subprocess.run(["bash", "-n", str(ROOT / "scripts/swarm.sh")], check=True)
    subprocess.run(["bash", "-n", str(ROOT / "scripts/backup.sh")], check=True)


@pytest.mark.skipif(not shutil.which("docker"), reason="CLI docker absente (rendu vérifié sur l'hôte Docker)")
def test_stack_renders_with_docker(tmp_path):
    for env in ("local", "prod"):
        r = subprocess.run(["bash", str(ROOT / "scripts/swarm.sh"), "render", env], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "MAM_TAG": "test", "HOME": str(tmp_path)})
        if "absent (copier" in r.stderr or "Cannot connect to the Docker daemon" in r.stderr:
            pytest.skip("mam.env / production.env non créés")
        assert r.returncode == 0, r.stderr


def test_mxl_overlay_ingest_reads_the_domain_api_reads_the_catalog():
    """Ingest MXL sous Swarm (stack.mxl.yml, ajouté si MXL_DOMAIN) : l'ingest (image media-mxl) monte le domaine de son
    nœud en lecture seule sur /mxl ; l'api ne le monte pas et lit le catalogue publié par l'ingest (MXL_CATALOG=1),
    sans contrainte de placement en plus (MXL possible avec l'ingest sur un worker)."""
    mxl = load("stack.mxl.yml")["services"]
    assert set(mxl) == {"api", "ingest"}
    assert mxl["ingest"]["image"].startswith("${MAM_IMAGE_MEDIA_MXL")
    (vol,) = mxl["ingest"]["volumes"]
    assert vol["type"] == "bind" and vol["target"] == "/mxl" and vol["read_only"] is True and vol["source"].startswith("${MXL_DOMAIN")
    assert mxl["ingest"]["environment"]["MXL_DOMAINS"] == "/mxl"
    assert mxl["api"]["environment"] == {"MXL_DOMAINS": "/mxl", "MXL_CATALOG": "1"} and "volumes" not in mxl["api"]
    for svc in ("api", "ingest"):
        assert "placement" not in mxl[svc].get("deploy", {}), svc
    script = (ROOT / "scripts/swarm.sh").read_text()
    assert "--target media-mxl" in script and 'files+=(-c "$SWARM_DIR/stack.mxl.yml")' in script
    assert "mam-mxl.conf" in script                                     # domaine recréé à chaque démarrage


@pytest.mark.skipif(not shutil.which("docker"), reason="CLI docker absente (rendu vérifié sur l'hôte Docker)")
def test_stack_renders_with_mxl(tmp_path):
    r = subprocess.run(["bash", str(ROOT / "scripts/swarm.sh"), "render", "local"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "MAM_TAG": "test", "HOME": str(tmp_path), "MXL_DOMAIN": "/dev/shm/mxl"})
    if "absent (copier" in r.stderr or "Cannot connect to the Docker daemon" in r.stderr:
        pytest.skip("mam.env non créé")
    assert r.returncode == 0, r.stderr
    services = yaml.safe_load(r.stdout)["services"]
    assert services["ingest"]["image"] == "mam-media-mxl:test"
    assert any(v.get("source") == "/dev/shm/mxl" and v["target"] == "/mxl" for v in services["ingest"]["volumes"])
    assert not any(v.get("target") == "/mxl" for v in services["api"]["volumes"])
    assert services["api"]["environment"]["MXL_CATALOG"] == "1"
    assert services["api"]["deploy"]["placement"]["constraints"] == ["node.labels.mam.app == true"]


# --- Compose (développement local) --------------------------------------------------------------------------

def compose(name: str = "docker-compose.yml") -> dict:
    return yaml.safe_load((ROOT / name).read_text())


def test_compose_storage_mounter_is_the_only_privileged_service():
    services = compose()["services"]
    for name, svc in services.items():
        assert ("SYS_ADMIN" in set(svc.get("cap_add", []))) == (name == "storage-mounter"), name
        assert not svc.get("privileged"), name
    for name in ("api", "indexer", "transcoder", "ingest"):
        binds = [v for v in services[name]["volumes"] if isinstance(v, dict) and v.get("target") == "/storages"]
        assert binds and binds[0]["bind"]["propagation"] == "rslave", name
    assert all("ports" not in svc for svc in compose("docker-compose.storage-test.yml")["services"].values())


def test_dockerfile_targets_used_by_compose_and_swarm():
    dockerfile = (ROOT / "Dockerfile").read_text()
    for target in ("deps", "runtime", "media", "mounter"):
        assert re.search(rf"^FROM \S+ AS {target}$", dockerfile, re.M), target
    services = compose()["services"]
    for service, target in (("api", "runtime"), ("search-sync", "runtime"), ("workflow", "runtime"), ("ffmpeg-launcher", "runtime"),
                            ("indexer", "media"), ("transcoder", "media"), ("ingest", "media"), ("storage-mounter", "mounter")):
        assert services[service]["build"]["target"] == target, service
    script = (ROOT / "scripts/swarm.sh").read_text()
    for target in ("runtime", "media", "mounter"):
        assert f"--target {target}" in script
    stack = load("stack.yml")["services"]
    assert {s for s, v in stack.items() if v["image"].startswith("${MAM_IMAGE_MEDIA")} == {"db-backup", "indexer", "transcoder", "transcoder-extra", "ingest"}
    assert {s for s, v in stack.items() if v["image"].startswith("${MAM_IMAGE_RUNTIME")} == {"api", "search-sync", "ffmpeg-launcher", "workflow", "script-proxy", "guardian", "mos-gateway"}


def test_swarm_reindex_options_and_nightly_repair_documented():
    """Réparation nocturne de l'index (remplace l'ancien CronJob Kubernetes) : option --repair transmise, option
    inconnue refusée avant tout appel à Docker, planification décrite dans le guide de déploiement."""
    import subprocess
    text = (ROOT / "scripts/swarm.sh").read_text()
    assert 'reindex) shift; cmd_reindex "$@"' in text and 'python -m mam.cli reindex "$@"' in text
    out = subprocess.run(["bash", str(ROOT / "scripts/swarm.sh"), "reindex", "--supprimer-tout"], capture_output=True, text=True,
                         cwd=ROOT, timeout=30)
    assert out.returncode != 0 and "option de reindex inconnue" in (out.stdout + out.stderr)
    assert "scripts/swarm.sh reindex --repair" in (ROOT / "docs/deployment.md").read_text()


def test_no_kubernetes_deployment_left():
    """La cible est Docker Swarm (et Compose en local) : plus de manifests, chart, kustomize ni procédure Kubernetes."""
    import re
    import subprocess
    files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                           capture_output=True, text=True).stdout.split()
    assert not [f for f in files if re.search(r"(^|/)(k8s|helm|charts?|kustomization\.ya?ml|minikube)", f, re.I)]
    pattern = re.compile(r"kubectl|minikube|kustomiz|helm |\bhpa\b|CronJob|Kubernetes", re.I)
    allowed = {"tests/test_monitoring.py", "tests/test_deploy_files.py", "tests/fixtures/compose_exporter_metrics.txt", "CLAUDE.md"}
    hits = [f for f in files if f not in allowed and not f.startswith("mam/api/swagger/") and (ROOT / f).is_file()
            and f.endswith((".py", ".md", ".yml", ".yaml", ".sh", ".toml", ".example", ".js", ".mjs", ".json", ".txt", "Dockerfile"))
            and pattern.search((ROOT / f).read_text(encoding="utf-8", errors="ignore"))]
    assert not hits, hits


def test_api_multiple_workers_with_shared_metrics_and_memory_limits():
    """Test de charge : l'API à un seul processus saturait un cœur ; plusieurs processus (API_WORKERS) avec des
    métriques agrégées (dossier partagé en mémoire), et des limites mémoire pour les services qui n'en avaient pas."""
    import yaml
    root = SWARM.parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]
    api = compose["api"]
    assert "--workers $${API_WORKERS:-2}" in api["command"]
    # Propriétaire et mode explicites : sinon Docker remonte le tmpfs en 755 root au redémarrage du conteneur (reboot).
    assert api["tmpfs"] == [f'{api["environment"]["PROMETHEUS_MULTIPROC_DIR"]}:uid=10001,gid=10001,mode=0700']
    for svc, var in (("api", "API_MEMORY"), ("postgres", "POSTGRES_MEMORY"), ("minio", "MINIO_MEMORY"), ("redis", "REDIS_MEMORY")):
        assert compose[svc]["mem_limit"].startswith("${" + var + ":-"), svc
    stack = load("stack.yml")["services"]["api"]
    assert "--workers $${API_WORKERS:-2}" in stack["command"]
    # Swarm ignore l'option `tmpfs:` de Compose : volume tmpfs (constaté au déploiement réel : l'API plantait).
    assert "tmpfs" not in stack
    assert {"type": "tmpfs", "target": stack["environment"]["PROMETHEUS_MULTIPROC_DIR"]} in stack["volumes"]
    es = load("stack.yml")["services"]["elasticsearch"]["secrets"]
    assert es == [{"source": "es_password", "target": "es_password", "uid": "1000", "gid": "0", "mode": 0o400}]
    assert len(stack["environment"]) > 2                                  # environnement commun (*app-env) conservé
