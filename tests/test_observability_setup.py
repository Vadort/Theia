"""Préparation de la supervision : seul le compte de statistiques Elasticsearch est créé ; les comptes et rôles de
l'ancienne pile de logs (Kibana, Filebeat, Grafana) sont supprimés ; aucune donnée (index, data stream) n'est touchée."""
import pytest

from mam import observability_setup as setup


class FakeES:
    def __init__(self, existing=()):
        self.calls, self.existing = [], set(existing)

    def call(self, method, path, body=None, **_):
        self.calls.append((method, path))
        if method == "DELETE":
            return (200 if path in self.existing else 404), b"{}"
        return 200, b"{}"


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    monkeypatch.setenv("ES_MONITOR_PASSWORD", "x" * 20)


def test_only_monitor_account_and_obsolete_accounts_removed():
    es = FakeES(existing={"/_security/user/mam-filebeat", "/_security/role/mam_logs_reader"})
    setup.setup_elasticsearch(es, sleep=lambda _: None)
    puts = [p for m, p in es.calls if m == "PUT"]
    assert puts == ["/_security/role/mam_es_monitor", "/_security/user/mam-es-monitor"]
    deletes = [p for m, p in es.calls if m == "DELETE"]
    assert set(deletes) == {f"/_security/user/{u}" for u in ("mam-filebeat", "mam-logs", "mam-grafana")} | \
        {f"/_security/role/{r}" for r in ("mam_logs_writer", "mam_logs_reader", "mam_cluster_info")}
    assert all(p.startswith("/_security/") for p in deletes)                 # jamais d'index ni de data stream
    assert not any("kibana" in p or "_ilm" in p or "_index_template" in p for _, p in es.calls)


def test_required_secrets_no_longer_include_elastic_logs_accounts():
    assert setup.REQUIRED == ["ES_PASSWORD", "ES_MONITOR_PASSWORD", "PG_MONITOR_PASSWORD"]


def test_unexpected_error_on_obsolete_account_stops_setup():
    class Broken(FakeES):
        def call(self, method, path, body=None, **kw):
            return (500, b"{}") if method == "DELETE" else super().call(method, path, body)
    with pytest.raises(setup.SetupError):
        setup.setup_elasticsearch(Broken(), sleep=lambda _: None)
