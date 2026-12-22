"""Priorité des jobs : ordre dans la file Valkey, workflows et sous-workflows, droits, envois."""
import json
import uuid

import fakeredis
from sqlalchemy import select

from mam.models import Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, SendJob, Storage, WorkflowRun
from mam.queue import TaskQueue
from mam.workflows import engine
from tests.test_workflows import add_asset, body, world  # noqa: F401


def _queue():
    return TaskQueue(fakeredis.FakeRedis(decode_responses=True), max_retries=3, visibility_timeout=60, dedup_ttl=600)


def _order(q, n):
    return [q.reserve("derive", timeout=0.01).asset_id for _ in range(n)]


def test_queue_order_by_level_then_arrival():
    q = _queue()
    for a in "abcdef":
        q.enqueue("derive", "proxy", a)
    assert q.prioritize("derive", "proxy", "d", 1)
    assert q.prioritize("derive", "proxy", "e", 3)
    assert q.prioritize("derive", "proxy", "f", 1)          # même niveau que d : derrière lui
    assert q.prioritize("derive", "proxy", "c", 2)
    assert not q.prioritize("derive", "proxy", "absent", 3)
    assert not q.prioritize("derive", "thumbnail", "a", 3)  # autre type de tâche
    assert q.waiting("derive") == 6
    assert _order(q, 6) == ["e", "c", "d", "f", "a", "b"]


def test_queue_priority_removed_kept_on_retry_and_dedup():
    q = _queue()
    for a in "abc":
        q.enqueue("derive", "proxy", a)
    q.prioritize("derive", "proxy", "c", 3)
    assert not q.enqueue("derive", "proxy", "c")            # toujours une seule fois en file
    task = q.reserve("derive", timeout=0.01)
    assert task.asset_id == "c" and q.fail(task, "panne") is True
    again = q.reserve("derive", timeout=0.01)               # nouvel essai : toujours prioritaire
    assert again.asset_id == "c" and again.attempts == 1 and json.loads(again.raw)["priority"] == 3
    q.ack(again)
    q.prioritize("derive", "proxy", "b", 2)
    q.prioritize("derive", "proxy", "b", 0)
    assert "priority" not in q.r.lrange("mam:q:derive", 0, -1)[-1] and sorted(_order(q, 2)) == ["a", "b"]
    assert q.enqueue("derive", "proxy", "c")                # verrou anti-doublon bien levé


def test_workflow_run_priority_order_children_and_rights(world):  # noqa: F811
    client, Session, h, ids = world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    runs = []
    for i in range(3):
        a = add_asset(Session, ids["rushes"], title=f"m{i}", status=AssetStatus.INDEXED)
        runs.append(client.post(f"/workflows/{wf['id']}/runs", headers=h["alice"], json={"asset_id": str(a)}).json()["id"])
    with Session() as s:                                     # sous-workflow de la dernière
        last = s.get(WorkflowRun, uuid.UUID(runs[2]))
        child = engine.create_run(s, last_wf(s, last), None, f"call:{last.id}:n1:d1:abcd", "workflow.call")
        s.commit()
        child_id = child.id
    url = f"/workflow-runs/{runs[2]}"
    assert client.patch(url, headers=h["bob"], json={"priority": "urgent"}).status_code == 403
    assert client.patch(url, headers=h["alice"], json={"priority": "maximale"}).status_code == 422
    assert client.patch(url, headers=h["alice"], json={}).status_code == 422
    r = client.patch(url, headers=h["alice"], json={"priority": "urgent"})
    assert r.status_code == 200 and r.json()["priority"] == "urgent"
    listed = {x["id"]: x["priority"] for x in client.get("/workflow-runs", headers=h["bob"]).json()["items"]}
    assert listed[runs[2]] == "urgent" and listed[runs[0]] is None
    with Session() as s:
        assert s.get(WorkflowRun, child_id).priority == 3
        assert str(s.scalar(engine._ready_query(engine.utcnow())).run_id) in (runs[2], str(child_id))
        s.get(WorkflowRun, uuid.UUID(runs[0])).status = "succeeded"
        s.commit()
    assert client.patch(f"/workflow-runs/{runs[0]}", headers=h["alice"], json={"priority": "high"}).status_code == 409
    assert client.patch(url, headers=h["alice"], json={"priority": None}).json()["priority"] is None


def last_wf(s, run):
    from mam.models import Workflow
    return s.get(Workflow, run.workflow_id)


def test_media_job_and_send_priority(ctx, world):  # noqa: F811
    client, Session, h, ids = world
    queue = ctx[3]
    a = add_asset(Session, ids["rushes"], status=AssetStatus.INDEXED)
    with Session() as s:
        d = Derivative(asset_id=a, kind=DerivativeKind.PROXY, status=DerivativeStatus.PENDING, format="mp4", storage_key=f"d/{a}")
        st = Storage(name="NAS", protocol="smb", host="nas", share="x", folder_id=ids["rushes"], tags=["ply"], enabled=True, read_only=False)
        s.add_all([d, st])
        s.flush()
        jobs = [SendJob(asset_id=a, storage_id=st.id, filename=f"{n}.mxf", status="pending") for n in "ab"]
        s.add_all(jobs)
        s.commit()
        did, sid = d.id, jobs[1].id
    queue.enqueue("derive", "proxy", "autre")
    queue.enqueue("derive", "proxy", str(a))
    assert client.patch(f"/jobs/{did}", headers=h["bob"], json={"priority": "high"}).status_code == 403     # lecture seule
    assert client.patch(f"/jobs/{did}", headers=h["carol"], json={"priority": "high"}).status_code == 404   # invisible
    r = client.patch(f"/jobs/{did}", headers=h["alice"], json={"priority": "high"})
    assert r.status_code == 200 and r.json()["priority"] == "high" and r.json()["can_prioritize"]
    assert queue.reserve("derive", timeout=0.01).asset_id == str(a)
    assert not client.get("/jobs", headers=h["bob"]).json()["items"][0]["can_prioritize"]
    r = client.patch(f"/sends/{sid}", headers=h["alice"], json={"priority": "medium"})
    assert r.status_code == 200 and r.json()["priority"] == "medium" and r.json()["can_prioritize"]
    with Session() as s:
        first = s.scalars(select(SendJob).where(SendJob.status == "pending").order_by(SendJob.priority.desc(), SendJob.created_at)).first()
        assert first.id == sid and s.get(Asset, a) is not None
        s.get(Derivative, did).status = DerivativeStatus.READY
        s.commit()
    assert client.patch(f"/jobs/{did}", headers=h["alice"], json={"priority": None}).status_code == 409
