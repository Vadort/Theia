"""Nom « Theia » partout où il est visible, sans renommer les composants internes (paquet `mam`, services, variables
MAM_*, clés Redis, métriques) : interface, API et Swagger, Grafana, Kibana, alertes, documentation."""
import json
import pathlib
import re
import subprocess
import xml.etree.ElementTree as ET

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
OLD = re.compile(r"\bMAM\b(?![_\-\w])")
SKIP = {"CLAUDE.md", "swagger-ui-bundle.js", "swagger-ui.css", "LICENSE", "NOTICE"}
TEXT = {".py", ".js", ".mjs", ".html", ".css", ".md", ".yml", ".yaml", ".json", ".ndjson", ".sh", ".example", ".toml", ".svg"}


def tracked_files():
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True).stdout
    for name in sorted(set(out.split())):
        p = ROOT / name
        if p.name in SKIP or "versions" in p.parts or not p.exists() or p.name == "test_branding.py":
            continue                                          # CLAUDE.md : consignes ; migrations : historique figé
        if p.suffix in TEXT or p.name in ("Dockerfile", ".env.example"):
            yield p


def test_old_product_name_no_longer_visible_anywhere():
    leftovers = [f"{p.relative_to(ROOT)}:{i}: {line.strip()[:100]}" for p in tracked_files()
                 for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
                 if OLD.search(line) and "ancien nom (migration Grafana)" not in line]
    assert not leftovers, "ancien nom encore présent :\n" + "\n".join(leftovers[:20])


def test_internal_identifiers_kept():
    """Les identifiants techniques ne changent pas : déploiement, données et tableaux de bord continuent de fonctionner."""
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "MAM_ENV" in compose and "mam:q:" in (ROOT / "docker-compose.monitoring.yml").read_text()
    assert (ROOT / "mam" / "__init__.py").exists()
    from mam import metrics
    assert metrics.BUILD_INFO._name == "mam_build_info"


def test_interface_shell_and_favicon():
    html = (ROOT / "mam/ui/static/index.html").read_text()
    assert "<title>Theia</title>" in html and 'rel="icon" href="favicon.svg"' in html
    svg = ET.parse(ROOT / "mam/ui/static/favicon.svg").getroot()
    assert svg.tag.endswith("svg") and svg.get("viewBox") == "0 0 32 32"
    icons = (ROOT / "mam/ui/static/js/icons.js").read_text()
    crescent = re.search(r"crescent: '([^']+)'", icons).group(1)
    assert any(el.get("d") == crescent for el in svg.iter() if el.tag.endswith("path"))     # même tracé que le logo
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert '"ui/static/*.svg"' in pyproject                                                  # présent dans l'image


def test_favicon_served(ctx):
    r = ctx[0].get("/ui/favicon.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")


def test_api_and_swagger_named_theia(ctx):
    from mam.api.main import app
    spec = app.openapi()
    assert spec["info"]["title"] == "Theia API" and "Theia" in spec["info"]["description"]
    assert not OLD.search(json.dumps(spec, ensure_ascii=False))
    page = ctx[0].get("/docs").text
    assert "<title>Theia API" in page and "Retour à Theia" in page and "favicon.svg" in page


def test_observability_named_theia():
    boards = sorted((ROOT / "deploy/monitoring/grafana/dashboards").glob("*.json"))
    assert boards and all(json.loads(b.read_text())["title"].startswith("Theia — ") for b in boards)
    assert all(json.loads(b.read_text())["uid"].startswith("mam-") for b in boards)          # uid inchangés (liens)
    prov = yaml.safe_load((ROOT / "deploy/monitoring/grafana/provisioning/dashboards/mam.yml").read_text())
    assert prov["providers"][0]["folder"] == "Theia"
    ds = yaml.safe_load((ROOT / "deploy/monitoring/grafana/provisioning/datasources/datasources.yml").read_text())
    logs = next(d for d in ds["datasources"] if d["uid"] == "mam-logs")
    assert logs["name"] == "Logs Theia"                                                       # référencée par uid
    # l'ancienne source (même uid) est supprimée par Grafana avant la création : sinon « uid already exists » au démarrage
    assert ds["deleteDatasources"] == [{"name": "Logs MAM", "orgId": 1}]
    kibana = [json.loads(line) for line in (ROOT / "deploy/logs/kibana-objects.ndjson").read_text().splitlines() if line.strip()]
    titles = [o["attributes"]["title"] for o in kibana if o["type"] != "index-pattern"]
    assert titles and all(t.startswith("Theia — ") for t in titles)
    rules = (ROOT / "deploy/monitoring/rules/mam-alerts.yml").read_text()
    assert "Service Theia" in rules
