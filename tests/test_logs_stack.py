"""Configuration de la collecte des logs (Kibana + Filebeat) : vérifications statiques."""
import json
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _compose(name):
    return yaml.safe_load((ROOT / name).read_text())


def test_versions_aligned_with_elasticsearch():
    es = _compose("docker-compose.yml")["services"]["elasticsearch"]["image"].rsplit(":", 1)[1]
    logs = _compose("docker-compose.logs.yml")["services"]
    assert logs["kibana"]["image"].endswith(f":{es}") and logs["filebeat"]["image"].endswith(f":{es}")


def test_no_secret_values_and_no_env_file():
    logs = _compose("docker-compose.logs.yml")["services"]
    for name, svc in logs.items():
        assert "env_file" not in svc, f"{name} recevrait tous les secrets de Theia"
        for key, value in (svc.get("environment") or {}).items():
            if re.search(r"PASSWORD|KEY", key):
                assert str(value).startswith("${"), f"{name}.{key} : valeur en clair"


def test_kibana_local_only_by_default():
    ports = _compose("docker-compose.logs.yml")["services"]["kibana"]["ports"]
    assert ports == ["127.0.0.1:5601:5601"]


def test_filebeat_scope_and_output():
    cfg = yaml.safe_load((ROOT / "deploy/logs/filebeat.yml").read_text())
    assert cfg["output.elasticsearch"]["index"] == "logs-mam-default"
    assert cfg["setup.ilm.enabled"] is False and cfg["setup.template.enabled"] is False
    text = (ROOT / "deploy/logs/filebeat.yml").read_text()
    assert "com_docker_compose_project" in text  # collecte limitée au projet
    assert "${FILEBEAT_PASSWORD}" in text


def test_kibana_objects_references_resolve():
    objects = [json.loads(line) for line in (ROOT / "deploy/logs/kibana-objects.ndjson").read_text().splitlines()]
    ids = {(o["type"], o["id"]) for o in objects}
    assert ("dashboard", "mam-logs-dashboard") in ids
    for o in objects:
        for ref in o["references"]:
            assert (ref["type"], ref["id"]) in ids, f"référence absente : {ref}"
    dv = next(o for o in objects if o["type"] == "index-pattern")
    assert dv["attributes"]["title"] == "logs-mam-*" and dv["attributes"]["timeFieldName"] == "@timestamp"


def test_setup_script_syntax_and_no_password_in_arguments():
    script = ROOT / "scripts/logs-setup.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text()
    assert "--data-binary @-" in text and "curl -sS -K -" in text  # secrets par stdin uniquement
    assert not re.search(r"-u\s+\"?\$KIBANA_USER", text)


def test_env_example_lists_logs_variables():
    text = (ROOT / ".env.example").read_text()
    for var in ("KIBANA_SYSTEM_PASSWORD", "FILEBEAT_PASSWORD", "KIBANA_USER_PASSWORD", "KIBANA_ENCRYPTION_KEY", "LOGS_RETENTION_DAYS"):
        assert f"\n{var}=" in text


def test_filebeat_script_levels_and_fields(tmp_path):
    """Le processeur JavaScript de Filebeat (ES5) : champs Theia et niveau des logs d'infrastructure (service.name
    déjà posé par le processeur précédent)."""
    import shutil

    import pytest
    if not shutil.which("node"):
        pytest.skip("node absent")
    cfg = yaml.safe_load((ROOT / "deploy/logs/filebeat.yml").read_text())
    src = next(p for p in cfg["processors"] if "script" in p and "mam.message" in p["script"]["source"])["script"]["source"]
    cases = [
        ({"mam.message": "requête HTTP", "mam.level": "error", "mam.service": "api", "mam.environment": "production"},
         {"svc": "api", "lvl": "error", "msg": "requête HTTP", "env": "production"}),
        ({"message": '{"log.level": "ERROR", "message": "disque plein"}', "service.name": "elasticsearch"},
         {"svc": "elasticsearch", "lvl": "error", "msg": "disque plein", "env": None}),
        ({"message": "[2026-11-25T13:28:03.798+00:00][WARN ][plugins.x] attention", "service.name": "kibana"},
         {"svc": "kibana", "lvl": "warning"}),
        ({"message": "2026-11-25 12:00:00 UTC [1] FATAL:  échec", "service.name": "postgres"},
         {"svc": "postgres", "lvl": "critical"}),
        ({"message": "{pas du json", "service.name": "elasticsearch"},
         {"svc": "elasticsearch", "lvl": None, "msg": "{pas du json"}),
        # champs ECS tirés des logs de Theia : code d'événement, erreur, pile (déplacée, sans doublon), logger
        ({"mam.message": "montage du stockage en échec", "mam.level": "error", "mam.service": "storage-mounter",
          "mam.event": "storage_mount_failed", "mam.error": "OSError: refusé", "mam.exception": "Traceback…", "mam.logger": "mam.storages"},
         {"svc": "storage-mounter", "lvl": "error", "action": "storage_mount_failed", "err": "OSError: refusé", "stack": "Traceback…",
          "mamexc": None, "logger": "mam.storages"}),
        # infrastructure : logfmt (Prometheus, exporters), JSON « level » (Grafana), Zap (Jaeger), glog (cAdvisor),
        # Redis, alembic, uvicorn
        ({"message": 'time=2026-11-27T18:01:46Z level=ERROR source=indices.go:724 msg="error getting alias information" err="403"',
          "service.name": "elasticsearch-exporter"},
         {"lvl": "error", "msg": "error getting alias information"}),
        ({"message": "time=2026-11-27T17:55:28Z level=INFO source=main.go:1278 msg=\"Server is ready to receive web requests.\"",
          "service.name": "prometheus"}, {"lvl": "info", "msg": "Server is ready to receive web requests."}),
        ({"message": '{"level":"info","logger":"live","msg":"Initialized channel handler","t":"2026"}', "service.name": "grafana"},
         {"lvl": "info", "msg": "Initialized channel handler", "logger": "live"}),
        ({"message": '{"error":"not found","level":"error","msg":"Request error"}', "service.name": "grafana"},
         {"lvl": "error", "msg": "Request error", "err": "not found"}),
        ({"message": "2026-11-27T13:31:38.146Z\twarn\tgrpc@v1.84.0/clientconn.go:1533\t[core] échec", "service.name": "jaeger"},
         {"lvl": "warning"}),
        ({"message": "I1126 18:46:01.845721       1 cadvisor.go:179] Starting cAdvisor", "service.name": "cadvisor"}, {"lvl": "info"}),
        ({"message": "E1126 18:46:01.845721       1 manager.go:1] échec", "service.name": "cadvisor"}, {"lvl": "error"}),
        ({"message": "1:M 27 Nov 2026 18:00:56.178 * Background saving terminated with success", "service.name": "redis"}, {"lvl": "info"}),
        ({"message": "1:M 27 Nov 2026 18:00:56.178 # WARNING memory overcommit", "service.name": "redis"}, {"lvl": "warning"}),
        ({"message": "INFO  [alembic.runtime.migration] Running upgrade", "service.name": "api"}, {"lvl": "info"}),
        ({"message": "ERROR:    Exception in ASGI application", "service.name": "api"}, {"lvl": "error"}),
        ({"message": "MinIO Object Storage Server", "service.name": "minio"}, {"lvl": None}),
    ]
    harness = src + """
function Ev(f){this.f=f;}
Ev.prototype.Get=function(k){return k in this.f?this.f[k]:null;};
Ev.prototype.Put=function(k,v){this.f[k]=v;};
Ev.prototype.Delete=function(k){delete this.f[k];};
var cases=JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(function(c){var e=new Ev(c);processEvent(e);
  return {svc:e.Get("service.name"),lvl:e.Get("log.level"),msg:e.Get("message"),env:e.Get("service.environment"),
          action:e.Get("event.action"),err:e.Get("error.message"),stack:e.Get("error.stack_trace"),mamexc:e.Get("mam.exception"),
          logger:e.Get("log.logger")};})));
""".replace("processEvent(e)", "process_(e)")
    # « process » est le nom imposé par Filebeat mais réservé sous Node : renommage pour le test.
    harness = harness.replace("function process(event)", "function process_(event)", 1)
    script = tmp_path / "fb.js"
    script.write_text(harness)
    out = subprocess.run(["node", str(script), json.dumps([c for c, _ in cases])], capture_output=True, text=True, check=True)
    for got, (_, want) in zip(json.loads(out.stdout), cases):
        for key, value in want.items():
            assert got[key] == value, (got, want)


def test_filebeat_service_name_for_compose_swarm_and_ffmpeg_jobs(tmp_path):
    """Nom du service (service.name) : projet Compose « mam », pile Swarm « mam » (préfixe retiré), conteneurs
    FFmpeg dédiés ; tout autre conteneur de l'hôte, et Filebeat lui-même, est ignoré."""
    import shutil

    import pytest
    if not shutil.which("node"):
        pytest.skip("node absent")
    cfg = yaml.safe_load((ROOT / "deploy/logs/filebeat.yml").read_text())
    src = next(p for p in cfg["processors"] if "script" in p and "com_docker_stack_namespace" in p["script"]["source"])["script"]["source"]
    src = src.replace("function process(event)", "function process_(event)", 1) + "\nregister({project: \"mam\"});"
    cases = [
        ({"container.labels.com_docker_compose_project": "mam", "container.labels.com_docker_compose_service": "api"}, "api"),
        ({"container.labels.com_docker_stack_namespace": "mam", "container.labels.com_docker_swarm_service_name": "mam_search-sync"}, "search-sync"),
        ({"container.labels.mam_ffmpeg-job": "1234"}, "ffmpeg-job"),
        # conteneur FFmpeg dédié : il hérite des étiquettes Compose de l'image mam-transcoder, mais reste « ffmpeg-job »
        ({"container.labels.mam_ffmpeg-job": "1234", "container.labels.com_docker_compose_project": "mam",
          "container.labels.com_docker_compose_service": "transcoder", "stream": "stderr", "message": "Invalid data\n"}, "ffmpeg-job"),
        ({"container.labels.com_docker_stack_namespace": "mam", "container.labels.com_docker_swarm_service_name": "mam_filebeat"}, None),
        ({"container.labels.com_docker_compose_project": "autre", "container.labels.com_docker_compose_service": "api"}, None),
        ({"container.labels.com_docker_stack_namespace": "traefik", "container.labels.com_docker_swarm_service_name": "traefik_proxy"}, None),
    ]
    harness = src + """
function Ev(f){this.f=f;this.cancelled=false;}
Ev.prototype.Get=function(k){return k in this.f?this.f[k]:null;};
Ev.prototype.Put=function(k,v){this.f[k]=v;};
Ev.prototype.Cancel=function(){this.cancelled=true;};
var cases=JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(function(c){var e=new Ev(c);process_(e);return e.cancelled?null:e.Get("service.name");})));
"""
    script = tmp_path / "svc.js"
    script.write_text(harness)
    out = subprocess.run(["node", str(script), json.dumps([c for c, _ in cases])], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == [want for _, want in cases]


def test_filebeat_ffmpeg_job_progress_dropped_and_errors_kept(tmp_path):
    """Jobs FFmpeg : le flux d'avancement (-progress pipe:1 sur stdout, lu par le lanceur) n'est pas un log et est
    ignoré ; la sortie d'erreur devient un log de niveau error avec l'identifiant du job."""
    import shutil

    import pytest
    if not shutil.which("node"):
        pytest.skip("node absent")
    cfg = yaml.safe_load((ROOT / "deploy/logs/filebeat.yml").read_text())
    src = next(p for p in cfg["processors"] if "script" in p and "com_docker_stack_namespace" in p["script"]["source"])["script"]["source"]
    src = src.replace("function process(event)", "function process_(event)", 1) + "\nregister({project: \"mam\"});"
    labels = {"container.labels.mam_ffmpeg-job": "job-42", "container.labels.com_docker_compose_project": "mam",
              "container.labels.com_docker_compose_service": "transcoder"}
    cases = [dict(labels, stream="stdout", message="frame=5317\n"), dict(labels, stream="stdout", message="out_time_us=1200000\n"),
             dict(labels, stream="stdout", message="progress=continue\n"),
             dict(labels, stream="stderr", message="[mov,mp4] moov atom not found\n")]
    harness = src + """
function Ev(f){this.f=f;this.cancelled=false;}
Ev.prototype.Get=function(k){return k in this.f?this.f[k]:null;};
Ev.prototype.Put=function(k,v){this.f[k]=v;};
Ev.prototype.Cancel=function(){this.cancelled=true;};
var cases=JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(function(c){var e=new Ev(c);process_(e);return e.cancelled?null:
  {svc:e.Get("service.name"),lvl:e.Get("log.level"),msg:e.Get("message"),job:e.Get("mam.job_id"),action:e.Get("event.action")};})));
"""
    script = tmp_path / "ff.js"
    script.write_text(harness)
    out = json.loads(subprocess.run(["node", str(script), json.dumps(cases)], capture_output=True, text=True, check=True).stdout)
    assert out[:3] == [None, None, None]
    assert out[3] == {"svc": "ffmpeg-job", "lvl": "error", "msg": "FFmpeg : [mov,mp4] moov atom not found", "job": "job-42",
                      "action": "ffmpeg_error"}


def test_filebeat_decodes_json_logs_of_every_theia_service():
    """Décodage reconnu à la forme des logs de Theia ({"ts": …}), pas à une liste de services : storage-mounter et
    ffmpeg-launcher étaient sinon indexés sans niveau, avec le JSON brut comme message."""
    import re as _re

    from mam.logs import JsonFormatter
    import logging as _logging
    cfg = yaml.safe_load((ROOT / "deploy/logs/filebeat.yml").read_text())
    cond = next(p["if"]["regexp"]["message"] for p in cfg["processors"] if "if" in p)
    for service in ("storage-mounter", "ffmpeg-launcher", "api"):
        line = JsonFormatter(service).format(_logging.LogRecord("x", _logging.INFO, __file__, 1, "message", (), None))
        assert _re.search(cond, line), (service, cond, line[:40])


def test_filebeat_scripts_contain_no_variable_expansion():
    """Filebeat développe les ${…} de sa configuration avant de lire les scripts : une variable (ou un signe dollar)
    écrite dans un script l'empêchait de démarrer. Le projet est passé en paramètre (params → register)."""
    cfg = yaml.safe_load((ROOT / "deploy/logs/filebeat.yml").read_text())
    scripts = [p["script"] for p in cfg["processors"] if "script" in p]
    assert scripts and all("$" not in s["source"] for s in scripts)
    first = scripts[0]
    assert first["params"] == {"project": "${COMPOSE_PROJECT:mam}"} and "function register(params)" in first["source"]
