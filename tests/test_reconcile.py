import uuid
from datetime import timedelta

import fakeredis
import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.auth import utcnow
from mam.db import Base
from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus
from mam.queue import TaskQueue
from mam.reconcile import reconcile


@pytest.fixture
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)
    return Session, queue


def add(Session, status=AssetStatus.PENDING, kind=None, age=3600, derivatives=()):
    asset_id = uuid.uuid4()
    with Session() as s:
        s.add(Asset(id=asset_id, title="t", filename="f", mime_type="video/mp4", size_bytes=1,
                    storage_key=f"o/{asset_id}", status=status,
                    media_metadata={"detected_kind": kind} if kind else None))
        for k, st in derivatives:
            s.add(Derivative(asset_id=asset_id, kind=k, status=st, format="x", attempts=0, storage_key=f"d/{asset_id}/{k.value}"))
        s.commit()
        old = utcnow() - timedelta(seconds=age)  # vieillit les lignes (updated_at)
        s.execute(update(Asset).where(Asset.id == asset_id).values(updated_at=old))
        s.execute(update(Derivative).where(Derivative.asset_id == asset_id).values(updated_at=old))
        s.commit()
    return str(asset_id)


def queued(queue, name):
    return sorted((t["type"], t["asset_id"]) for t in
                  [__import__("json").loads(x) for x in queue.r.lrange(f"mam:q:{name}", 0, -1)])


def test_requeues_stuck_assets_only(env):
    Session, queue = env
    stuck_pending = add(Session, AssetStatus.PENDING)
    stuck_processing = add(Session, AssetStatus.PROCESSING)
    add(Session, AssetStatus.PENDING, age=10)          # récent : peut-être encore en file
    add(Session, AssetStatus.FAILED)                   # échec : relance explicite seulement
    add(Session, AssetStatus.INDEXED, kind=None)       # non média : rien à faire
    with Session() as s:
        report = reconcile(s, queue, stale_seconds=1800)
    assert report.index == 2
    assert queued(queue, "index") == sorted([("index", stuck_pending), ("index", stuck_processing)])


def test_requeues_stuck_and_missing_derivatives(env):
    Session, queue = env
    video_missing_both = add(Session, AssetStatus.INDEXED, kind="video")
    video_proxy_stuck = add(Session, AssetStatus.INDEXED, kind="video", derivatives=[
        (DerivativeKind.THUMBNAIL, DerivativeStatus.READY), (DerivativeKind.PROXY, DerivativeStatus.PROCESSING)])
    image_done = add(Session, AssetStatus.INDEXED, kind="image", derivatives=[
        (DerivativeKind.THUMBNAIL, DerivativeStatus.READY)])
    video_proxy_ready = add(Session, AssetStatus.INDEXED, kind="video", derivatives=[
        (DerivativeKind.THUMBNAIL, DerivativeStatus.FAILED), (DerivativeKind.PROXY, DerivativeStatus.READY)])
    add(Session, AssetStatus.INDEXED, kind="video", derivatives=[          # forme d'onde déjà là : rien à faire
        (DerivativeKind.THUMBNAIL, DerivativeStatus.READY), (DerivativeKind.PROXY, DerivativeStatus.READY),
        (DerivativeKind.WAVEFORM, DerivativeStatus.FAILED)])
    with Session() as s:
        report = reconcile(s, queue, stale_seconds=1800)
    assert (report.derive, report.missing_derivatives) == (1, 3)
    # Forme d'onde : seulement pour une vidéo dont le proxy est prêt (pas pour video_missing_both ni le proxy bloqué).
    assert queued(queue, "derive") == sorted([
        ("thumbnail", video_missing_both), ("proxy", video_missing_both), ("proxy", video_proxy_stuck),
        ("waveform", video_proxy_ready)])
    assert image_done not in str(queued(queue, "derive"))


def test_no_duplicate_when_task_still_queued(env):
    Session, queue = env
    asset_id = add(Session)
    queue.enqueue("index", "index", asset_id)
    with Session() as s:
        assert reconcile(s, queue, 1800).index == 0
    assert len(queued(queue, "index")) == 1


def test_recovers_after_redis_data_loss(env):
    """Scénario F1 du rapport : Redis perd tout, l'asset est rattrapé depuis PostgreSQL."""
    Session, queue = env
    asset_id = add(Session)
    queue.enqueue("index", "index", asset_id)
    queue.r.flushall()                                  # perte totale de Redis
    with Session() as s:
        assert reconcile(s, queue, 1800).index == 1
    assert queued(queue, "index") == [("index", asset_id)]


def test_cli_reconcile(env, monkeypatch, capsys):
    from mam import cli
    Session, queue = env
    add(Session)
    monkeypatch.setattr(cli, "get_session", Session)
    monkeypatch.setattr("mam.queue.get_queue", lambda: queue)
    assert cli.main(["reconcile", "--stale-seconds", "60"]) == 0
    assert "index=1" in capsys.readouterr().out
