"""Contrôles statiques des fichiers de déploiement (sans cluster) : cohérence Kustomize, sécurité,
ressources, sondes, références aux secrets et configurations. Ne remplace pas `kubectl apply --dry-run`."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / "deploy" / "k8s"
APP_IMAGE = "mam:dev"
RUNTIME_IMAGE = "mam-runtime:dev"   # API, search-sync, réindexation : image sans FFmpeg (cible runtime)
DATA_SERVICES = {"postgres", "redis", "minio", "elasticsearch"}


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def kustomizations():
    return sorted(K8S.rglob("kustomization.yaml"))


def base_docs():
    k = load(K8S / "base" / "kustomization.yaml")[0]
    return [d for r in k["resources"] for d in load(K8S / "base" / r)]


def pod_spec(doc):
    if doc["kind"] == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return doc["spec"]["template"]["spec"]


WORKLOADS = [d for d in base_docs() if d["kind"] in ("Deployment", "StatefulSet", "CronJob")]
ids = lambda d: d["metadata"]["name"]  # noqa: E731


@pytest.mark.parametrize("path", kustomizations(), ids=lambda p: str(p.parent.relative_to(K8S)))
def test_kustomization_references_exist(path):
    k = load(path)[0]
    for ref in k.get("resources", []):
        target = path.parent / ref
        assert target.is_file() or (target / "kustomization.yaml").is_file(), f"{ref} introuvable"
    for patch in k.get("patches", []):
        if "path" in patch:
            assert (path.parent / patch["path"]).is_file(), patch["path"]


@pytest.mark.parametrize("doc", WORKLOADS, ids=ids)
def test_containers_have_resources_and_pinned_images(doc):
    spec = pod_spec(doc)
    for c in spec.get("initContainers", []) + spec["containers"]:
        for kind in ("requests", "limits"):
            assert {"cpu", "memory"} <= set(c["resources"][kind]), f"{c['name']} : {kind} incomplets"
        image = c["image"]
        assert ":" in image and not image.endswith(":latest"), f"image non épinglée : {image}"


@pytest.mark.parametrize("doc", WORKLOADS, ids=ids)
def test_pod_security(doc):
    spec = pod_spec(doc)
    assert spec.get("automountServiceAccountToken") is False, "jeton de compte de service monté inutilement"
    containers = spec.get("initContainers", []) + spec["containers"]
    if all(c["image"] in (APP_IMAGE, RUNTIME_IMAGE) for c in containers):
        sec = spec["securityContext"]
        assert sec["runAsNonRoot"] is True and sec["runAsUser"] == 10001 and sec["seccompProfile"]["type"] == "RuntimeDefault"
        for c in containers:
            assert c["securityContext"]["allowPrivilegeEscalation"] is False
            assert c["securityContext"]["capabilities"]["drop"] == ["ALL"]
            assert c["securityContext"]["readOnlyRootFilesystem"] is True, f"{c['name']} : racine inscriptible"


def test_dockerfile_user_matches_pod_security():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert re.search(r"^USER 10001:10001$", dockerfile, re.M), "l'image doit s'exécuter sans privilèges"
    assert "EXPOSE 8000" in dockerfile


def test_probes_present():
    by_name = {ids(d): d for d in WORKLOADS}
    for name in DATA_SERVICES:
        assert "readinessProbe" in pod_spec(by_name[name])["containers"][0], f"{name} sans readinessProbe"
    api = pod_spec(by_name["api"])["containers"][0]
    assert api["readinessProbe"]["httpGet"]["path"] == "/ready" and api["livenessProbe"]["httpGet"]["path"] == "/health"


def test_stateful_deployments_never_overlap():
    for d in base_docs():
        if d["kind"] == "Deployment" and any("persistentVolumeClaim" in v for v in pod_spec(d).get("volumes", [])):
            assert d["spec"]["strategy"]["type"] == "Recreate", f"{ids(d)} : deux pods sur un volume RWO"


def test_no_secrets_committed_and_internal_services_only():
    for path in K8S.rglob("*.yaml"):
        for d in load(path):
            assert d.get("kind") != "Secret", f"Secret versionné : {path}"
            for gen in d.get("configMapGenerator", []) if d.get("kind") is None else []:
                for literal in gen.get("literals", []):
                    assert not re.search(r"PASSWORD|SECRET|TOKEN|_KEY=", literal), f"secret dans une ConfigMap : {literal}"
    for d in base_docs():
        if d["kind"] == "Service":
            assert d["spec"].get("type", "ClusterIP") == "ClusterIP", f"{ids(d)} exposé hors du cluster"


def test_secret_and_configmap_references_resolve():
    k = load(K8S / "base" / "kustomization.yaml")[0]
    configmaps = {g["name"] for g in k["configMapGenerator"]}
    example_keys = set(re.findall(r"^([A-Z0-9_]+)=", (ROOT / ".env.example").read_text(), re.M))
    text = "\n".join((K8S / "base" / r).read_text() for r in k["resources"])
    assert set(re.findall(r"secretRef: \{name: ([\w-]+)\}", text)) == {"mam-env"}
    for name, key in re.findall(r"secretKeyRef: \{name: ([\w-]+), key: (\w+)\}", text):
        assert name == "mam-env" and key in example_keys, f"clé {key} absente de .env.example"
    for name in re.findall(r"configMap(?:Key)?Ref: \{name: ([\w-]+)", text):
        assert name in configmaps, f"ConfigMap {name} non générée"


def test_overlay_patches_target_existing_containers():
    by_key = {(d["kind"], ids(d)): d for d in WORKLOADS}
    for patch in load(K8S / "overlays" / "minikube" / "resources.yaml"):
        target = by_key[(patch["kind"], ids(patch))]
        names = {c["name"] for c in pod_spec(target)["containers"]}
        assert {c["name"] for c in patch["spec"]["template"]["spec"]["containers"]} <= names


def test_production_example_retargets_app_image():
    k = load(K8S / "examples" / "production" / "kustomization.yaml")[0]
    assert [i["name"] for i in k["images"]] == [APP_IMAGE.split(":")[0], RUNTIME_IMAGE.split(":")[0]]
    assert all(i["newTag"] not in ("latest", "dev") for i in k["images"])


@pytest.mark.skipif(not shutil.which("docker"), reason="CLI docker absente")
def test_compose_config_is_valid(tmp_path):
    env = tmp_path / ".env"
    env.write_text((ROOT / ".env.example").read_text())
    proc = subprocess.run(["docker", "compose", "--env-file", str(env), "-f", str(ROOT / "docker-compose.yml"),
                           "config", "--services"], capture_output=True, text=True, cwd=tmp_path)
    if "env file" in proc.stderr and "not found" in proc.stderr:
        pytest.skip("env_file relatif au projet")
    assert proc.returncode == 0, proc.stderr
    assert set(proc.stdout.split()) == {"postgres", "redis", "minio", "elasticsearch", "api", "indexer",
                                        "transcoder", "search-sync", "ffmpeg-launcher", "ingest",
                                        "storage-mounter"}
    # Ports d'ingest : UDP, plage configurée, publiés en local seulement par défaut (ouverture = décision explicite)
    full = subprocess.run(["docker", "compose", "--env-file", str(env), "-f", str(ROOT / "docker-compose.yml"),
                           "config", "--format", "json"], capture_output=True, text=True, cwd=tmp_path)
    if full.returncode != 0 and "env file" in full.stderr and "not found" in full.stderr:
        pytest.skip("env_file relatif au projet (pas de .env local) : ports vérifiés sur le serveur")
    assert full.returncode == 0, full.stderr
    import json
    ports = json.loads(full.stdout)["services"]["ingest"]["ports"]
    assert {(p["protocol"], p["host_ip"], p["target"]) for p in ports} == {("udp", "127.0.0.1", t) for t in range(9000, 9004)}


def test_storage_mounter_is_the_only_privileged_service():
    """Seul storage-mounter a CAP_SYS_ADMIN ; les autres voient les montages en lecture seule (ingest excepté)."""
    compose = load(ROOT / "docker-compose.yml")[0]["services"]
    for name, svc in compose.items():
        caps = set(svc.get("cap_add", []))
        assert ("SYS_ADMIN" in caps) == (name == "storage-mounter"), name
        assert not svc.get("privileged"), name
    m = compose["storage-mounter"]
    assert "ports" not in m and m["build"]["target"] == "mounter"
    assert any(v.get("bind", {}).get("propagation") == "rshared" for v in m["volumes"] if isinstance(v, dict))
    for name in ("api", "indexer", "transcoder", "ingest"):
        binds = [v for v in compose[name]["volumes"] if isinstance(v, dict) and v.get("target") == "/storages"]
        assert binds and binds[0]["bind"]["propagation"] == "rslave", name
        assert binds[0].get("read_only", False) is (name != "ingest"), name
    test = load(ROOT / "docker-compose.storage-test.yml")[0]["services"]
    assert all("ports" not in svc for svc in test.values())                # serveurs de test non publiés


def test_ffmpeg_only_where_needed():
    """FFmpeg (image mam:dev) seulement pour l'indexer et le transcoder ; les autres utilisent l'image runtime."""
    images = {doc["metadata"]["name"]: {c["image"] for c in pod_spec(doc)["containers"]} for doc in WORKLOADS
              if any(c["image"] in (APP_IMAGE, RUNTIME_IMAGE) for c in pod_spec(doc)["containers"])}
    assert images["indexer"] == {APP_IMAGE} and images["transcoder"] == {APP_IMAGE}
    assert images["api"] == {RUNTIME_IMAGE} and images["search-sync"] == {RUNTIME_IMAGE}


def test_dockerfile_targets_and_compose_use_them():
    dockerfile = (ROOT / "Dockerfile").read_text()
    for target in ("deps", "runtime", "media", "mounter"):
        assert re.search(rf"^FROM \S+ AS {target}$", dockerfile, re.M), target
    assert "pip uninstall -y pip" in dockerfile and "ldd /usr/bin/ffmpeg" in dockerfile
    compose = (ROOT / "docker-compose.yml").read_text()
    for service, target in (("api", "runtime"), ("search-sync", "runtime"), ("ffmpeg-launcher", "runtime"),
                            ("indexer", "media"), ("transcoder", "media"), ("ingest", "media"), ("storage-mounter", "mounter")):
        assert re.search(rf"\n  {service}:\n    build: \{{context: \., target: {target}\}}", compose), service
