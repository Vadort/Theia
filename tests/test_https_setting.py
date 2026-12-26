"""Paramètres → Connexions → HTTPS : imposé par défaut, désactivable sans redéployer ; ce que Traefik lit."""
from pathlib import Path

import pytest
import yaml

from mam.auth import hash_password
from mam.models import AuditEvent, User

PW = "mot de passe solide"
RULE = "Host(`theia.lan`) || Host(`10.1.2.3`)"
SWARM = Path(__file__).resolve().parents[1] / "deploy" / "swarm"


@pytest.fixture
def app(ctx, monkeypatch):
    monkeypatch.setenv("HTTPS_ROUTER_RULE", RULE)
    monkeypatch.setenv("MAM_PUBLIC_URL", "https://theia.lan")
    client, _, Session, _ = ctx
    with Session() as s:
        s.add_all([User(username="chef", password_hash=hash_password(PW), is_admin=True), User(username="alice", password_hash=hash_password(PW))])
        s.commit()

    def head(name):
        return {"Authorization": "Bearer " + client.post("/auth/login", json={"username": name, "password": PW}).json()["access_token"]}
    return client, Session, head


def test_required_by_default_then_off_and_on(app):
    client, Session, head = app
    h = head("chef")
    assert client.get("/settings/https", headers=h).json() == {"required": True, "available": True, "host": "theia.lan"}
    assert client.get("/internal/traefik").json() == {}                         # la redirection de secours s'applique
    assert client.put("/settings/https", json={"required": False}, headers=h).json()["required"] is False
    assert client.get("/internal/traefik").json()["http"]["routers"] == {
        "mam-http": {"rule": RULE, "entryPoints": ["web"], "service": "mam@swarm", "priority": 1000}}
    assert client.put("/settings/https", json={"required": True}, headers=h).json()["required"] is True
    assert client.get("/internal/traefik").json() == {}
    with Session() as s:
        assert s.query(AuditEvent).filter_by(action="settings_updated").count() == 2


def test_administrators_only_and_hidden_from_outside(app):
    client, _, head = app
    assert client.get("/settings/https", headers=head("alice")).status_code == 403
    assert client.put("/settings/https", json={"required": False}, headers=head("alice")).status_code == 403
    assert client.get("/settings/https").status_code == 401
    assert client.get("/internal/traefik", headers={"X-Forwarded-Host": "theia.lan"}).status_code == 404


def test_without_traefik_the_setting_says_how_to_install(app, monkeypatch):
    client, _, head = app
    h = head("chef")
    monkeypatch.delenv("HTTPS_ROUTER_RULE")
    assert client.get("/settings/https", headers=h).json() == {"required": False, "available": False, "host": None}
    r = client.put("/settings/https", json={"required": False}, headers=h)
    assert r.status_code == 409 and "scripts/install.sh --https" in r.json()["detail"]
    assert client.get("/internal/traefik").status_code == 404


def test_traefik_redirects_unless_told_otherwise():
    prod = yaml.safe_load((SWARM / "stack.prod.yml").read_text())["services"]
    cmd = prod["traefik"]["command"]
    assert "--providers.http.endpoint=http://api:8000/internal/traefik" in cmd
    assert not any("redirections" in c for c in cmd)                             # prioritaire sur toute route : réglage sans effet
    assert prod["api"]["environment"]["HTTPS_ROUTER_RULE"] == prod["api"]["deploy"]["labels"]["traefik.http.routers.mam.rule"]
    http = yaml.safe_load((SWARM / "traefik-dynamic.yml").read_text())["http"]
    r = http["routers"]["to-https"]
    assert (r["rule"], r["entryPoints"], r["priority"], r["middlewares"]) == ("PathPrefix(`/`)", ["web"], 1, ["to-https"])
    assert http["middlewares"]["to-https"]["redirectScheme"] == {"scheme": "https", "permanent": False}   # 301 : retenu par le navigateur
