"""Paramètres → Outils (GET /settings/tools) : seuls les outils réellement déclarés sont listés, jamais d'adresse
inventée ; Grafana par son adresse publique (sauf localhost) ou son port sur l'hôte de l'interface."""
from types import SimpleNamespace

from mam.api.settings_routes import tools_for


def settings(url="", port="", docs=True, traefik="", grafana_ip="", traefik_ip=""):
    return SimpleNamespace(grafana_public_url=url, grafana_port=port, api_docs_enabled=docs, traefik_public_url=traefik,
                           grafana_ip_port=grafana_ip, traefik_ip_port=traefik_ip)


def ids(tools):
    return [t.id for t in tools]


def test_nothing_declared_lists_only_api_docs():
    assert ids(tools_for(settings())) == ["api-docs"]
    assert ids(tools_for(settings(docs=False))) == []


def test_grafana_by_port_when_public_url_is_localhost():
    (g, _) = tools_for(settings(url="http://localhost:3000", port="3000"))
    assert g.id == "grafana" and g.url is None and g.port == 3000
    assert [l.path for l in g.links] == ["/d/mam-overview", "/d/mam-logs", "/d/mam-traces", "/alerting/list"]


def test_grafana_public_url_wins():
    (g, _) = tools_for(settings(url="https://grafana.example.fr/", port="3000"))
    assert g.url == "https://grafana.example.fr" and g.port is None


def test_invalid_values_are_ignored():
    assert ids(tools_for(settings(url="localhost:3000", port="abc"))) == ["api-docs"]
    assert ids(tools_for(settings(url="javascript:alert(1)", port="70000", docs=False))) == []


def test_traefik_dashboard_listed_in_production():
    tools = tools_for(settings(url="https://grafana.theia.av", traefik="https://traefik.theia.av/", grafana_ip="3000",
                               traefik_ip="8443"))
    assert ids(tools) == ["grafana", "traefik", "api-docs"]
    g, t, _ = tools
    assert g.ip_port == 3000
    assert t.url == "https://traefik.theia.av" and t.path == "/dashboard/" and t.ip_port == 8443
    assert [l.path for l in t.links] == ["/dashboard/#/http/routers", "/dashboard/#/http/services"]
    assert ids(tools_for(settings(traefik="https://localhost"))) == ["api-docs"]   # jamais une adresse inutilisable
