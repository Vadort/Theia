"""Purge des historiques de jobs (mam.retention) : envois Send to et scans de stockage terminés de plus de N jours."""
import threading
import uuid
from datetime import datetime, timedelta, timezone

import fakeredis
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam import retention
from mam.db import Base
from mam.models import (AppSetting, AuditEvent, Asset, Derivative, DerivativeKind, DerivativeStatus, Folder, SendJob, Storage, StorageScan,
                        Workflow, WorkflowRun)

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=45)
RECENT = NOW - timedelta(days=5)


@pytest.fixture
def Session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _setup(s):
    f = Folder(name="Médias", path="/Médias")
    s.add(f)
    s.flush()
    st = Storage(name="NAS", protocol="nfs", host="nas", share="/v", options={}, folder_id=f.id)
    other = Storage(name="NAS2", protocol="nfs", host="nas2", share="/v", options={}, folder_id=f.id)
    a = Asset(code="AB12CD", title="Reportage", filename="r.mp4", mime_type="video/mp4", size_bytes=1,
              storage_key=f"originals/{uuid.uuid4()}", folder_id=f.id)
    s.add_all([st, other, a])
    s.flush()
    return st, other, a


def _send(s, a, st, status, at):
    j = SendJob(asset_id=a.id, storage_id=st.id, filename=f"{uuid.uuid4().hex}.mxf", status=status,
                created_at=at, updated_at=at, finished_at=at if status in ("done", "failed") else None)
    s.add(j)
    return j


def _scan(s, st, status, at):
    sc = StorageScan(storage_id=st.id, status=status, trigger="watch", created_at=at,
                     ended_at=at if status in ("completed", "failed", "cancelled") else None)
    s.add(sc)
    return sc


def test_old_finished_jobs_are_deleted_recent_and_active_kept(Session):
    with Session() as s:
        st, other, a = _setup(s)
        old_done, old_failed = _send(s, a, st, "done", OLD), _send(s, a, st, "failed", OLD)
        old_pending, old_running = _send(s, a, st, "pending", OLD), _send(s, a, st, "processing", OLD)
        recent_done = _send(s, a, st, "done", RECENT)
        old_scans = [_scan(s, st, "completed", OLD - timedelta(hours=i)) for i in range(1, 4)]
        old_running_scan = _scan(s, st, "running", OLD - timedelta(hours=10))
        recent_scan = _scan(s, st, "completed", RECENT)
        s.commit()
        keep = {old_pending.id, old_running.id, recent_done.id}
        keep_scans = {old_running_scan.id, recent_scan.id}

    with Session() as s:
        assert retention.purge(s, 30, now=NOW) == {"send_jobs": 2, "storage_scans": 3, "derivative_jobs": 0, "workflow_runs": 0, "workflow_media_jobs": 0, "audit_events": 0}
        assert {j.id for j in s.scalars(select(SendJob))} == keep
        assert {x.id for x in s.scalars(select(StorageScan))} == keep_scans
    del old_done, old_failed, old_scans


def test_last_scan_of_each_storage_is_kept_even_if_old(Session):
    with Session() as s:
        st, other, a = _setup(s)
        _scan(s, st, "completed", OLD - timedelta(days=1))
        last_st = _scan(s, st, "failed", OLD)
        last_other = _scan(s, other, "completed", OLD)                 # stockage sans scan récent
        s.commit()
        expected = {last_st.id, last_other.id}

    with Session() as s:
        assert retention.purge(s, 30, now=NOW)["storage_scans"] == 1
        assert {x.id for x in s.scalars(select(StorageScan))} == expected


def test_derivative_files_are_never_purged_and_zero_disables(Session):
    with Session() as s:
        st, other, a = _setup(s)
        s.add(Derivative(asset_id=a.id, kind=DerivativeKind.PROXY, status=DerivativeStatus.READY, format="mp4",
                         storage_key=f"proxies/{a.id}.mp4", created_at=OLD, updated_at=OLD))
        _send(s, a, st, "done", OLD)
        s.commit()

    with Session() as s:
        assert retention.purge(s, 0, now=NOW) == {"send_jobs": 0, "storage_scans": 0, "derivative_jobs": 0, "workflow_runs": 0, "workflow_media_jobs": 0, "audit_events": 0}  # 0 : désactivée
        assert s.scalar(select(func.count()).select_from(SendJob)) == 1
        retention.purge(s, 30, now=NOW)
        assert s.scalar(select(func.count()).select_from(SendJob)) == 0
        assert s.scalar(select(func.count()).select_from(Derivative)) == 1              # le proxy reste


def test_proxy_and_thumbnail_jobs_leave_the_jobs_page_but_keep_their_file(Session):
    with Session() as s:
        a = _setup(s)[2]
        for kind, status, at in ((DerivativeKind.PROXY, DerivativeStatus.READY, OLD), (DerivativeKind.THUMBNAIL, DerivativeStatus.READY, RECENT),
                                 (DerivativeKind.PIVOT, DerivativeStatus.PENDING, OLD), (DerivativeKind.WAVEFORM, DerivativeStatus.FAILED, OLD)):
            s.add(Derivative(asset_id=a.id, kind=kind, status=status, format="x", storage_key=f"d/{kind.value}", created_at=at, updated_at=at))
        s.commit()
        assert retention.preview(s, 30, 30, now=NOW)["jobs"] == 2
        assert retention.purge(s, 30, now=NOW)["derivative_jobs"] == 2
        assert retention.purge(s, 30, now=NOW)["derivative_jobs"] == 0
    with Session() as s:
        rows = {d.kind: d for d in s.scalars(select(Derivative))}
        assert {k for k, d in rows.items() if d.removed_at} == {DerivativeKind.PROXY, DerivativeKind.WAVEFORM}
        proxy = rows[DerivativeKind.PROXY]
        assert proxy.status is DerivativeStatus.READY and proxy.storage_key == "d/proxy" and proxy.updated_at.replace(tzinfo=timezone.utc) == OLD


def test_periodic_purge_runs_once_across_replicas(Session, monkeypatch):
    calls = []
    monkeypatch.setattr(retention, "purge", lambda db, days, audit_days=0, workflow_days=None: calls.append((days, workflow_days, audit_days)) or {})
    r = fakeredis.FakeRedis()
    waits = []

    class FastStop(threading.Event):                                   # premier tour immédiat, puis arrêt
        def wait(self, timeout=None):
            waits.append(timeout)
            return len(waits) > 1

    t1 = retention.run_periodically(Session, r, FastStop(), audit_days=90)
    t1.join(2)
    waits.clear()
    t2 = retention.run_periodically(Session, r, FastStop(), audit_days=90)   # second réplica : verrou pris
    t2.join(2)
    assert calls == [(30, 30, 90)]                                     # rien d'enregistré : JOBS_RETENTION_DAYS pour les deux
    with Session() as s:                                               # changement dans Paramètres : pris au passage suivant
        s.add(AppSetting(key=retention.SETTING_KEY, value={"jobs_days": 7, "workflow_days": 0}))
        s.commit()
    waits.clear()
    retention.run_periodically(Session, fakeredis.FakeRedis(), FastStop()).join(2)
    assert calls[1:] == [(7, 0, 0)]


def test_sends_and_workflows_have_their_own_duration(Session):
    with Session() as s:
        wf = Workflow(name="w", trigger="manual", graph={"nodes": [], "edges": []})
        s.add(wf)
        s.flush()
        for days, status in ((5, "succeeded"), (20, "failed"), (400, "running")):
            s.add(WorkflowRun(workflow_id=wf.id, workflow_version=1, trigger_key=f"k{days}", triggered_by="manual", graph={}, status=status,
                              finished_at=None if status == "running" else NOW - timedelta(days=days), created_at=NOW - timedelta(days=days)))
        s.commit()
        assert retention.preview(s, 30, 10, now=NOW) == {"jobs": 0, "workflows": 1}
        assert retention.preview(s, 30, 0, now=NOW)["workflows"] == 0
        assert retention.purge(s, 3, now=NOW, workflow_days=0)["workflow_runs"] == 0      # 0 : conservés
        assert retention.purge(s, 0, now=NOW, workflow_days=10)["workflow_runs"] == 1
        assert s.scalar(select(func.count()).select_from(WorkflowRun)) == 2               # récent, et en cours


def test_audit_events_older_than_retention_are_deleted(Session):
    with Session() as s:
        s.add_all([AuditEvent(action="login", outcome="success", created_at=NOW - timedelta(days=120)),
                   AuditEvent(action="login_failed", outcome="denied", created_at=NOW - timedelta(days=91)),
                   AuditEvent(action="grant_set", outcome="success", created_at=NOW - timedelta(days=89))])
        s.commit()
    with Session() as s:
        assert retention.purge(s, 0, now=NOW, audit_days=0)["audit_events"] == 0       # 0 : audit conservé
        assert retention.purge(s, 30, now=NOW, audit_days=90)["audit_events"] == 2
        assert [e.action for e in s.scalars(select(AuditEvent))] == ["grant_set"]
