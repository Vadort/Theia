"""Documentation de l'API : Swagger UI (/docs) et schéma OpenAPI (/openapi.json).

- page et fichiers accessibles, servis par l'API (aucune ressource externe, aucun script en ligne), en-têtes de sécurité ;
- schéma valide (openapi-spec-validator), généré depuis le code, cohérent avec les dépendances d'authentification :
  routes publiques, rôles (permissions, session, administrateur), jeton média, erreurs communes ;
- exemples conformes au schéma ; aucun secret ; export par la ligne de commande ; désactivation par configuration ;
- comportement de l'authentification inchangé."""
import json
import os
import re
import subprocess
import sys

import pytest
from openapi_spec_validator import validate
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
from jsonschema import Draft202012Validator

from mam.api.main import app
from mam.api.openapi import EXAMPLES, TAGS

PUBLIC = {("get", "/health"), ("get", "/ready"), ("post", "/auth/login"), ("get", "/setup/status"), ("get", "/auth/methods"),
          ("get", "/auth/oidc/login"), ("get", "/auth/oidc/callback"), ("post", "/auth/oidc/session"),      # connexion d'entreprise
          ("get", "/integrations/premiere.ccx"), ("get", "/integrations/aftereffects.ccx"),
          ("get", "/integrations/ingest-agent"), ("get", "/integrations/ingest-agent/{filename}"), ("post", "/setup"),
          ("post", "/workflow-hooks/{run_id}/{node_id}"),       # signature HMAC dans l'adresse, pas de session
          ("post", "/workflow-triggers/{workflow_id}/webhook")}  # déclencheur Webhook : adresse signée, pas de session


@pytest.fixture(scope="module")
def spec():
    return app.openapi()


def operations(spec):
    return [(m, p, o) for p, item in spec["paths"].items() for m, o in item.items()]


# --- Swagger UI -------------------------------------------------------------------------------------------

def test_swagger_ui_page_served_locally_with_security_headers(ctx):
    client = ctx[0]
    r = client.get("/docs")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    html = r.text
    assert 'data-openapi-url="/openapi.json"' in html and "/docs/static/swagger-ui-bundle.js" in html
    assert not re.search(r'(src|href)="(https?:)?//', html)                       # aucune ressource externe
    assert not re.search(r"<script>[^<]", html)                                   # aucun script en ligne
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "connect-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-eval" not in csp and r.headers["x-content-type-options"] == "nosniff"
    for name, kind in (("swagger-ui-bundle.js", "javascript"), ("swagger-ui.css", "css"), ("mam-docs.js", "javascript"),
                       ("LICENSE", "")):                                                # licence Apache-2.0 jointe
        f = client.get(f"/docs/static/{name}")
        assert f.status_code == 200 and kind in f.headers["content-type"], name
        assert "script-src 'self'" in f.headers["content-security-policy"]
    init = client.get("/docs/static/mam-docs.js").text
    assert "persistAuthorization: false" in init and "validatorUrl: null" in init   # jeton jamais stocké, aucun appel externe


def test_redoc_and_default_cdn_pages_not_exposed(ctx):
    assert ctx[0].get("/redoc").status_code == 404


def test_docs_can_be_disabled():
    code = ("from fastapi.testclient import TestClient; from mam.api.main import app; c = TestClient(app); "
            "print(c.get('/docs').status_code, c.get('/openapi.json').status_code, c.get('/docs/static/swagger-ui.css').status_code, "
            "c.get('/health').status_code)")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "API_DOCS_ENABLED": "false"},
                         capture_output=True, text=True, timeout=120)
    assert out.stdout.strip().splitlines()[-1].split() == ["404", "404", "404", "200"], out.stderr[-500:]   # logs JSON avant


# --- Schéma ---------------------------------------------------------------------------------------------

def test_schema_endpoint_valid_and_generated_from_code(ctx, spec):
    r = ctx[0].get("/openapi.json")
    assert r.status_code == 200 and r.json() == json.loads(json.dumps(spec))
    validate(r.json())                                                            # OpenAPI 3.1 valide
    assert r.json()["openapi"].startswith("3.1")
    # toutes les routes de l'application sont décrites (rien d'écrit à la main)
    from fastapi.routing import APIRoute
    documented = {p for p in spec["paths"]}
    for router_mod in ("auth", "token", "folder", "asset", "version", "media", "job", "ingest", "storage", "settings",
                       "metadata_field", "group", "send", "subclip"):
        mod = __import__(f"mam.api.{router_mod}_routes", fromlist=["router"])
        for route in mod.router.routes:
            if isinstance(route, APIRoute) and route.include_in_schema:
                assert route.path in documented, route.path


def test_every_operation_documented_in_french_with_tag_and_access(spec):
    tags = {t["name"] for t in TAGS}
    for method, path, op in operations(spec):
        where = f"{method.upper()} {path}"
        assert op.get("summary") and not op["operationId"].startswith(op["summary"].lower().replace(" ", "_")), where
        assert "**Accès** :" in op["description"], where
        assert op.get("tags") and set(op["tags"]) <= tags, where
        assert op["responses"], where


def test_security_derived_from_dependencies(spec):
    schemes = spec["components"]["securitySchemes"]
    assert schemes["bearerAuth"] == {"type": "http", "scheme": "bearer", "bearerFormat": "jeton opaque",
                                     "description": schemes["bearerAuth"]["description"]}
    assert schemes["mediaAccess"]["in"] == "query" and schemes["mediaAccess"]["name"] == "access"
    ops = {(m, p): o for m, p, o in operations(spec)}
    public = {k for k, o in ops.items() if o["security"] == []}
    assert public == PUBLIC
    for k, o in ops.items():
        if k not in PUBLIC:
            assert "401" in o["responses"] and "403" in o["responses"], k
    roles = lambda m, p: set(ops[(m, p)]["security"][0]["bearerAuth"])  # noqa: E731
    assert roles("get", "/users") == {"users"}                       # session admin ou token « users »
    assert roles("delete", "/users/{user_id}") >= {"users.manage", "session"}   # droit sur l'outil, session
    assert roles("post", "/ingest/sources") >= {"ingest.manage", "session"}
    assert roles("post", "/tokens") == {"session"}
    assert roles("delete", "/assets/{asset_id}") == {"delete"}
    assert roles("put", "/assets/{asset_id}/fields") == {"edit"}
    assert roles("get", "/assets") == {"read"}
    assert roles("post", "/assets") == {"upload"}
    media = ops[("get", "/assets/{asset_id}/proxy")]["security"]
    assert {"mediaAccess": []} in media and {"bearerAuth": ["read"]} in media and len(media) == 2   # OU, pas ET
    assert ops[("get", "/users")]["x-mam-access"] == "droit `users.manage` (session, ou token d'API muni de la permission `users`)"
    assert ops[("patch", "/users/{user_id}")]["x-mam-access"] == "droit `users.manage`"
    assert "404" in ops[("get", "/assets/{asset_id}")]["responses"]
    assert spec["components"]["responses"]["Unauthorized"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Erreur"}


def test_no_secret_in_schema(spec):
    text = json.dumps(spec)
    assert not re.search(r"mam_(pat|media)_[A-Za-z0-9_-]{12,}", text)            # aucun vrai jeton
    for word in ("MOUNTER_TOKEN", "LAUNCHER_TOKEN", "change-me", "POSTGRES_PASSWORD", "S3_SECRET"):
        assert word not in text


def _validator(spec, schema):
    """Valide une instance contre un schéma du document (références #/components/… résolues)."""
    registry = Registry().with_resource("urn:mam-openapi", Resource.from_contents(spec, default_specification=DRAFT202012))
    wrapped = json.loads(json.dumps(schema).replace('"#/components/', '"urn:mam-openapi#/components/'))
    return Draft202012Validator(wrapped, registry=registry)


def test_examples_match_the_generated_schema(spec):
    for (method, path), example in EXAMPLES.items():
        op = spec["paths"][path][method]
        if "request" in example:
            content = op["requestBody"]["content"]["application/json"]
            assert content["example"] == example["request"]
            errors = list(_validator(spec, content["schema"]).iter_errors(example["request"]))
            assert not errors, (method, path, [e.message for e in errors])
        if "response" in example:
            code, body = example["response"]
            content = op["responses"][code]["content"]["application/json"]
            assert content["example"] == body
            if "schema" in content:
                errors = list(_validator(spec, content["schema"]).iter_errors(body))
                assert not errors, (method, path, [e.message for e in errors])


def test_cli_exports_the_same_schema(tmp_path, spec):
    from mam.cli import main
    out = tmp_path / "openapi.json"
    assert main(["openapi", "-o", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8")) == json.loads(json.dumps(spec))


# --- Authentification inchangée ----------------------------------------------------------------------------

def test_authentication_behaviour_unchanged(ctx):
    client = ctx[0]
    assert client.get("/assets").status_code == 401
    assert client.get("/assets", headers={"Authorization": "Basic dXNlcjpwdw=="}).status_code == 401
    assert client.get("/assets", headers={"Authorization": "Bearer inconnu"}).status_code == 401
    r = client.get("/assets/00000000-0000-0000-0000-000000000000/proxy", params={"access": "mam_media_" + "x" * 200})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert client.get("/assets/00000000-0000-0000-0000-000000000000/proxy", params={"access": "faux"}).status_code == 401
