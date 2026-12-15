"""Paramètres → Outils (GET /settings/tools) : seuls les outils réellement déclarés sont listés, jamais d'adresse
inventée ; Grafana par son adresse publique (sauf localhost) ou son port sur l'hôte de l'interface."""
from types import SimpleNamespace

from mam.api.settings_routes import tools_for


def settings(url="", port="", docs=True):
    return SimpleNamespace(grafana_public_url=url, grafana_port=port, api_docs_enabled=docs)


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
