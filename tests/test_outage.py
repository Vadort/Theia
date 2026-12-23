"""Panne d'un service pendant un travail (constats de scripts/pannes) : attendre son retour, jamais un échec définitif."""
from datetime import timedelta

import pytest
import redis
from sqlalchemy import select, update

from mam import outage
from mam.models import Asset, WorkflowMediaJob
from mam.storage import ObjectNotFound, StorageError
from mam.transcoder.ffmpeg import FFmpegError
from mam.transcoder.remote import LauncherError
from mam.send import utcnow
from mam.workflows import media
from tests.test_workflow_media import H264, add_asset, fake_ffmpeg, fake_probe, graph_body, index, link, media_world, node, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import world  # noqa: F401


def test_outage_or_real_error():
    wrapped = RuntimeError("envoi")
    wrapped.__cause__ = StorageError("stockage objet injoignable")
    for exc in (redis.ConnectionError("x"), redis.TimeoutError("x"), StorageError("x"), LauncherError("x"), wrapped):
        assert outage.is_outage(exc), exc
    for exc in (ObjectNotFound("x"), FFmpegError("x"), ValueError("x"), RuntimeError("x"), None):
        assert not outage.is_outage(exc), exc
    assert [outage.delay(n).total_seconds() for n in (1, 2, 3, 9)] == [10, 20, 40, 300]


class Redis:
    up = False

    def ping(self):
        if not self.up:
            raise redis.ConnectionError("Error -3 connecting to redis:6379")


def _later(Session):
    with Session() as s:
        s.execute(update(WorkflowMediaJob).where(WorkflowMediaJob.retry_at.is_not(None)).values(retry_at=utcnow() - timedelta(seconds=1)))
        s.commit()


def _job(Session):
    with Session() as s:
        return s.scalars(select(WorkflowMediaJob)).one()


@pytest.fixture
def broken(media_world):
    client, Session, h, ids, storage, base, _runner, _q, tmp = media_world
    g = graph_body(ids, [node("tr", "media.transcode", container="mp4", video_codec="h264", audio_codec="aac")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)

    def run(ffmpeg):
        r = media.MediaRunner(Session, storage, str(tmp), ffmpeg=ffmpeg, probe=fake_probe(H264), require_mount=False)
        r.slots = None
        return r
    return Session, run


def test_redis_down_longer_than_three_attempts(broken, monkeypatch):
    Session, run = broken
    server = Redis()
    seen = []

    def ffmpeg(args, timeout, **kw):
        server.ping()
        fake_ffmpeg(args, timeout, **kw)
    runner = run(ffmpeg)
    monkeypatch.setattr(outage, "services_up", lambda r, s, real=outage.services_up: seen.append(1) or real(server, s))
    work(Session, runner)
    job = _job(Session)
    assert (job.status, job.attempts, job.detail) == ("pending", 1, outage.WAITING) and job.retry_at is not None
    for _ in range(20):                                              # panne longue : aucun essai consommé
        _later(Session)
        assert runner.run_once() is False
    assert _job(Session).attempts == 1 and len(seen) == 20
    server.up = True
    _later(Session)
    work(Session, runner)
    assert steps_of(Session, one_run(Session).id)["tr"].status == "succeeded" and _job(Session).attempts == 2


def test_service_that_answers_but_always_fails_ends_in_failure(broken):
    Session, run = broken

    def ffmpeg(*_a, **_k):
        raise StorageError("échec de l'envoi")
    runner = run(ffmpeg)
    for _ in range(media.MAX_CLAIMS + 2):
        work(Session, runner)
        _later(Session)
    job = _job(Session)
    assert (job.status, job.attempts) == ("failed", media.MAX_CLAIMS)


def test_damaged_media_still_fails_at_once(broken):
    Session, run = broken

    def ffmpeg(*_a, **_k):
        raise FFmpegError("Invalid data found when processing input")
    work(Session, run(ffmpeg))
    assert (_job(Session).status, _job(Session).attempts) == ("failed", 1)


def test_queue_task_survives_an_outage_and_the_others_wait():
    import threading

    import fakeredis

    from mam.queue import OUTAGE_RETRIES, TaskQueue
    from mam.runner import run_workers
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 900, 86400)
    for n in range(3):
        q.enqueue("derive", "proxy", f"a{n}")
    up, seen, stop, checks = [False], [], threading.Event(), []

    def handle(task):
        seen.append((task.asset_id, up[0]))
        if not up[0]:
            assert q.fail(task, "stockage objet injoignable", outage=True) is True
        else:
            q.ack(task)
            if q.waiting("derive") == 0:
                stop.set()

    def healthy():
        checks.append(1)
        if len(checks) == 4:
            up[0] = True
        return up[0]
    from mam import runner
    old, runner.OUTAGE_PAUSE_SECONDS = runner.OUTAGE_PAUSE_SECONDS, 0.01
    guard = threading.Timer(20, stop.set)
    guard.start()
    try:
        run_workers(q, "derive", handle, stop=stop, healthy=healthy)
    finally:
        guard.cancel()
        runner.OUTAGE_PAUSE_SECONDS = old
    assert [ok for _, ok in seen] == [False, True, True, True] and q.failed("derive") == []
    # Un service qui répond mais refuse toujours : abandon au bout du compte, jamais sans fin.
    q.enqueue("index", "index", "b")
    n = 0
    while (task := q.reserve("index", timeout=0.01)) is not None:
        q.fail(task, "refus", outage=True)
        n += 1
        assert n < 100
    assert n == OUTAGE_RETRIES + 3 and len(q.failed("index")) == 1


def test_dead_worker_is_replaced_within_three_minutes(monkeypatch):
    from mam.config import Settings
    monkeypatch.setenv("TASK_VISIBILITY_TIMEOUT", "900")               # ancien réglage gardé dans un .env
    assert Settings().task_visibility_timeout == 180


def test_end_of_task_is_kept_while_redis_is_down(monkeypatch):
    import fakeredis

    from mam import queue as queue_module
    q = queue_module.TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 180, 86400)
    q.enqueue("derive", "proxy", "a")
    task, real, calls = q.reserve("derive", 0.1), q._ack, []

    def flaky(**kw):
        calls.append(1)
        if len(calls) < 4:
            raise redis.ConnectionError("Error -3 connecting to redis:6379")
        return real(**kw)
    q._ack = flaky
    monkeypatch.setattr(queue_module.time, "sleep", lambda s: None)
    q.ack(task)
    assert len(calls) == 4 and q.stats("derive") == {"pending": 0, "processing": 0, "failed": 0}


def test_workflow_step_waits_for_the_service(broken, monkeypatch):
    from mam.models import WorkflowStep
    from mam.workflows import engine
    Session, _run = broken
    up, now = [False], utcnow()
    monkeypatch.setattr(outage, "services_up", lambda r, s: up[0])
    real = engine.run_action

    def action(brick, ctx):
        if not up[0]:
            raise StorageError("stockage objet injoignable")
        return real(brick, ctx)
    monkeypatch.setattr(engine, "run_action", action)

    def step():
        with Session() as s:
            return s.scalars(select(WorkflowStep).where(WorkflowStep.node_id == "tr")).one()
    for n in range(8):                                                 # bien plus que les trois essais
        assert engine.process_one(Session, max_attempts=3, now=now + timedelta(minutes=n))
    assert step().status == "ready" and step().attempts == 0 and step().error == outage.WAITING
    up[0] = True
    assert engine.process_one(Session, max_attempts=3, now=now + timedelta(minutes=9)) and step().status == "running"
