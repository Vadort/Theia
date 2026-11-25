import os
import uuid

import fakeredis
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam import cli
from mam.db import Base
from mam.models import Asset, AssetStatus
from mam.permissions import create_folder
from mam.search.index import MAPPING_VERSION, SearchIndex, build_document
from mam.search.reindex import LOCK_KEY, ReindexError, rebuild, repair, run_locked


class FakeCluster:
    """Sous-ensemble d'Elasticsearch : plusieurs index, alias, versions externes, bulk, search_after."""

    class _Indices:
        def __init__(self, c):
            self.c = c

        def exists_alias(self, name):
            return bool(self.c.aliases.get(name))

        def get_alias(self, name):
            return {i: {"aliases": {name: {}}} for i in self.c.aliases.get(name, set())}

        def create(self, index, settings, mappings, aliases=None):
            if index in self.c.data:
                return self.c._error(400)
            self.c.data[index] = {}
            for a in aliases or {}:
                self.c.aliases.setdefault(a, set()).add(index)

        def delete(self, index):
            if index not in self.c.data:
                return self.c._error(404)
            del self.c.data[index]
            for targets in self.c.aliases.values():
                targets.discard(index)

        def update_aliases(self, actions):
            for action in actions:  # appliquées ensemble : atomique
                (kind, spec), = action.items()
                targets = self.c.aliases.setdefault(spec["alias"], set())
                (targets.discard if kind == "remove" else targets.add)(spec["index"])

        def refresh(self, index):
            pass

    def __init__(self):
        self.data, self.aliases, self.ignore, self.fail_ids, self.writes = {}, {}, set(), set(), 0
        self.indices = FakeCluster._Indices(self)

    def options(self, ignore_status=()):
        self.ignore = {ignore_status} if isinstance(ignore_status, int) else set(ignore_status)
        return self

    def _error(self, status):
        if status not in self.ignore:
            raise RuntimeError(f"HTTP {status}")

    def _one(self, name):
        targets = sorted(self.aliases.get(name, set())) or [name]
        assert len(targets) == 1, "écriture sur un alias à plusieurs index"
        return self.data[targets[0]]

    def _write(self, docs, _id, doc, version):
        current = docs.get(_id)
        if current and current["version"] > version:
            return 409
        docs[_id] = doc
        self.writes += 1
        return 201

    def index(self, index, id, document, version, version_type):
        if self._write(self._one(index), id, document, version) == 409:
            self._error(409)

    def delete(self, index, id):
        docs = self._one(index)
        if id not in docs:
            return self._error(404)
        del docs[id]

    def bulk(self, operations):
        items, ops = [], list(operations)
        while ops:
            header = ops.pop(0)
            (action, meta), = header.items()
            docs = self._one(meta["_index"])
            if action == "index":
                doc = ops.pop(0)
                status = 500 if meta["_id"] in self.fail_ids else self._write(docs, meta["_id"], doc, meta["version"])
            else:
                status = 200 if docs.pop(meta["_id"], None) else 404
            items.append({action: {"_id": meta["_id"], "status": status, "error": None if status < 300 else "x"}})
        return {"errors": any(i[next(iter(i))]["status"] >= 300 for i in items), "items": items}

    def search(self, index, query, sort, size, source, track_total_hits, search_after=None):
        docs = sorted(self._one(index).items())
        if search_after:
            docs = [d for d in docs if d[0] > search_after[0]]
        return {"hits": {"hits": [{"_id": k, "_source": {"version": v["version"]}, "sort": [k]} for k, v in docs[:size]]}}

    def docs(self, alias="mam-assets"):
        return self._one(alias)


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    cluster = FakeCluster()
    index = SearchIndex(cluster, "mam-assets")
    index.ensure()
    with Session() as s:
        folder = create_folder(s, "Médias", None)
        ids = []
        for i in range(5):
            a = Asset(title=f"Média {i}", filename=f"m{i}.mp4", mime_type="video/mp4", size_bytes=1,
                      storage_key=f"k{i}", folder=folder, status=AssetStatus.INDEXED)
            s.add(a)
            ids.append(a)
        s.commit()
        ids = [str(a.id) for a in ids]
    return Session, cluster, index, ids


def test_rebuild_indexes_everything_and_swaps_alias(env):
    Session, cluster, index, ids = env
    index.upsert({"id": "fantome", "version": 1, "title": "supprimé depuis longtemps"})
    report = rebuild(Session, index, batch_size=2)
    assert report.indexed == 5 and not report.errors
    assert index.alias_targets() == [report.new_index] and report.new_index.startswith(f"mam-assets-v{MAPPING_VERSION}-")
    assert rebuild(Session, index).new_index != report.new_index     # noms uniques même à la seconde près
    assert report.removed_indices == [f"mam-assets-v{MAPPING_VERSION}"] and f"mam-assets-v{MAPPING_VERSION}" not in cluster.data
    assert sorted(cluster.docs()) == sorted(ids)                     # fantôme absent
    assert cluster.docs()[ids[0]]["folder_path"]                     # documents complets


def test_rebuild_keep_old(env):
    Session, cluster, index, _ = env
    report = rebuild(Session, index, keep_old=True)
    assert f"mam-assets-v{MAPPING_VERSION}" in cluster.data and index.alias_targets() == [report.new_index]


def test_changes_during_rebuild_are_caught_up(env):
    """search-sync écrit dans l'ancien index pendant la construction : rien ne doit être perdu."""
    Session, cluster, index, ids = env
    original_bulk, done = index.bulk, []

    def bulk_with_concurrent_changes(target, upserts, deletes=()):
        result = original_bulk(target, upserts, deletes)
        if not done and target != "mam-assets":
            # Après le 1er lot écrit dans le nouvel index : on modifie et supprime deux assets DE CE LOT.
            done.extend([upserts[0]["id"], upserts[1]["id"]])
            with Session() as s:
                changed = s.get(Asset, uuid.UUID(done[0]))
                changed.title = "Modifié pendant la reconstruction"
                s.delete(s.get(Asset, uuid.UUID(done[1])))
                s.commit()
                s.refresh(changed)
                index.upsert(build_document(changed, None))         # search-sync → ancien index
                index.delete(done[1])
        return result

    index.bulk = bulk_with_concurrent_changes
    report = rebuild(Session, index, batch_size=2)
    docs = cluster.docs()
    assert docs[done[0]]["title"] == "Modifié pendant la reconstruction" and docs[done[0]]["version"] == 2
    assert done[1] not in docs and len(docs) == 4
    assert (report.updated, report.deleted) == (1, 1)


def test_failed_rebuild_never_exposes_partial_index(env):
    Session, cluster, index, ids = env
    cluster.fail_ids = {ids[3]}
    with pytest.raises(ReindexError):
        rebuild(Session, index, batch_size=2)
    assert index.alias_targets() == [f"mam-assets-v{MAPPING_VERSION}"]                # l'ancien index reste en service
    assert list(cluster.data) == [f"mam-assets-v{MAPPING_VERSION}"]                   # index partiel supprimé


def test_repair_fixes_missing_stale_and_extra(env):
    Session, cluster, index, ids = env
    with Session() as s:
        for i in (0, 1):
            s.get(Asset, uuid.UUID(ids[i])).title = "v2"
        s.commit()
        assets = {a: s.get(Asset, uuid.UUID(a)) for a in ids}
        index.upsert(build_document(assets[ids[0]], None))          # à jour (version 2)
        stale = build_document(assets[ids[1]], None)
        index.upsert({**stale, "version": 1, "title": "ancien"})      # périmé
        for a in ids[2:4]:
            index.upsert(build_document(assets[a], None))            # à jour
    index.upsert({"id": "disparu", "version": 3})                     # asset supprimé de PostgreSQL
    report = repair(Session, index, batch_size=2)
    assert (report.indexed, report.updated, report.deleted, report.unchanged) == (1, 1, 1, 3)
    assert cluster.docs()[ids[1]]["title"] == "v2" and "disparu" not in cluster.docs()
    writes = cluster.writes
    again = repair(Session, index)
    assert (again.indexed, again.updated, again.deleted, again.unchanged) == (0, 0, 0, 5)
    assert cluster.writes == writes                                  # idempotent : aucune écriture


def test_repair_never_downgrades_newer_document(env):
    Session, cluster, index, ids = env
    rebuild(Session, index)
    cluster.docs()[ids[0]]["version"] = 99                           # écrit entre-temps par search-sync
    report = repair(Session, index)
    assert report.updated == 0 and cluster.docs()[ids[0]]["version"] == 99


def test_lock_prevents_concurrent_runs():
    r = fakeredis.FakeRedis(decode_responses=True)
    assert run_locked(r, lambda: "ok") == "ok" and not r.exists(LOCK_KEY)
    r.set(LOCK_KEY, "1")
    assert run_locked(r, lambda: "jamais") is None


def test_cli_reindex_exit_codes(env, monkeypatch, capsys):
    Session, cluster, index, ids = env
    redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(cli, "get_session", Session)
    monkeypatch.setattr("mam.search.index.get_search_index", lambda: index)
    monkeypatch.setattr("mam.queue.get_queue", lambda: type("Q", (), {"r": redis})())
    assert cli.main(["reindex"]) == 0 and "indexés=5" in capsys.readouterr().out
    assert cli.main(["reindex", "--repair"]) == 0 and "inchangés=5" in capsys.readouterr().out
    redis.set(LOCK_KEY, "1")
    assert cli.main(["reindex"]) == 2 and "déjà en cours" in capsys.readouterr().err
    redis.delete(LOCK_KEY)
    cluster.fail_ids = {ids[0]}
    assert cli.main(["reindex"]) == 1 and "n'a pas été modifié" in capsys.readouterr().err


@pytest.mark.skipif(not os.environ.get("TEST_ES_URL"), reason="TEST_ES_URL non défini")
def test_real_elasticsearch_rebuild(env):
    from elasticsearch import Elasticsearch
    Session, *_ = env
    client = Elasticsearch(os.environ["TEST_ES_URL"], basic_auth=("elastic", os.environ.get("TEST_ES_PASSWORD", "")))
    index = SearchIndex(client, f"mam-test-{uuid.uuid4().hex[:8]}")
    try:
        index.ensure()
        first = rebuild(Session, index, batch_size=2)
        index.refresh()
        assert first.indexed == 5 and len(index.scan_versions()) == 5
        assert repair(Session, index).unchanged == 5
    finally:
        for name in index.alias_targets():
            index.delete_index(name)
