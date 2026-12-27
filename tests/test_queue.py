import fakeredis
import pytest

from mam.queue import TaskQueue


@pytest.fixture
def q():
    return TaskQueue(fakeredis.FakeRedis(decode_responses=True), max_retries=3, visibility_timeout=60, dedup_ttl=3600)


def test_enqueue_reserve_ack(q):
    assert q.enqueue("index", "index", "a1")
    task = q.reserve("index", timeout=0.1)
    assert (task.type, task.asset_id, task.attempts) == ("index", "a1", 0)
    assert q.stats("index") == {"pending": 0, "processing": 1, "failed": 0}
    q.ack(task)
    assert q.stats("index") == {"pending": 0, "processing": 0, "failed": 0}


def test_fifo_order(q):
    q.enqueue("index", "index", "a1")
    q.enqueue("index", "index", "a2")
    assert q.reserve("index", 0.1).asset_id == "a1"
    assert q.reserve("index", 0.1).asset_id == "a2"


def test_reserve_empty_returns_none(q):
    assert q.reserve("index", timeout=0.1) is None


def test_dedup_while_pending_or_processing(q):
    assert q.enqueue("index", "index", "a1")
    assert not q.enqueue("index", "index", "a1")
    task = q.reserve("index", 0.1)
    assert not q.enqueue("index", "index", "a1")  # toujours en cours
    assert q.enqueue("index", "other", "a1")       # autre type = autre tâche
    q.ack(task)
    assert q.enqueue("index", "index", "a1")       # terminée : de nouveau possible
    assert q.stats("index")["pending"] == 2


def test_retries_then_failed_list(q):
    q.enqueue("derive", "proxy", "a1")
    for expected_attempts in range(3):
        task = q.reserve("derive", 0.1)
        assert task.attempts == expected_attempts
        requeued = q.fail(task, "ffmpeg exit 1")
    assert requeued is False
    assert q.reserve("derive", 0.1) is None
    [failed] = q.failed("derive")
    assert failed["asset_id"] == "a1" and failed["attempts"] == 3 and failed["error"] == "ffmpeg exit 1"
    assert q.enqueue("derive", "proxy", "a1")  # nouvelle tentative manuelle possible


def test_recover_stale_task(q, monkeypatch):
    q.enqueue("index", "index", "a1")
    q.reserve("index", 0.1)
    assert q.recover_stale("index") == 0       # pas encore expirée
    now = __import__("time").time()
    monkeypatch.setattr("mam.queue.time.time", lambda: now + 120)
    assert q.recover_stale("index") == 1
    task = q.reserve("index", 0.1)
    assert task.attempts == 1                  # l'abandon compte comme un échec


def test_late_ack_after_recovery_is_harmless(q, monkeypatch):
    q.enqueue("index", "index", "a1")
    stale = q.reserve("index", 0.1)
    now = __import__("time").time()
    monkeypatch.setattr("mam.queue.time.time", lambda: now + 120)
    q.recover_stale("index")
    fresh = q.reserve("index", 0.1)
    q.ack(stale)                               # ancien worker répond trop tard : sans effet
    assert q.stats("index")["processing"] == 1
    assert not q.enqueue("index", "index", "a1")  # verrou toujours tenu par la reprise
    q.ack(fresh)
    assert q.stats("index") == {"pending": 0, "processing": 0, "failed": 0}


def test_late_fail_after_recovery_returns_none(q, monkeypatch):
    q.enqueue("index", "index", "a1")
    stale = q.reserve("index", 0.1)
    now = __import__("time").time()
    monkeypatch.setattr("mam.queue.time.time", lambda: now + 120)
    q.recover_stale("index")
    assert q.fail(stale, "trop tard") is None   # ne doit pas marquer l'asset en échec
    assert q.stats("index") == {"pending": 1, "processing": 0, "failed": 0}


def test_failed_list_is_bounded(q, monkeypatch):
    monkeypatch.setattr("mam.queue.FAILED_LIST_MAX", 2)
    small = TaskQueue(q.r, max_retries=1, visibility_timeout=60, dedup_ttl=3600)
    for i in range(4):
        small.enqueue("x", "t", f"a{i}")
        small.fail(small.reserve("x", 0.1), "boom")
    assert [f["asset_id"] for f in small.failed("x")] == ["a3", "a2"]


def test_enqueue_is_single_atomic_script(q):
    """Le verrou et la tâche sont posés ensemble : jamais de verrou sans tâche."""
    calls = []
    original = q.r.execute_command

    def spy(*args, **kw):
        calls.append(args[0])
        return original(*args, **kw)

    q.r.execute_command = spy
    q.enqueue("index", "index", "a9")
    assert "EVALSHA" in calls
    assert not {"SET", "LPUSH"} & set(calls)  # aucune commande séparée côté client


def test_redis_read_timeout_exceeds_blocking_reserve(monkeypatch):
    """La lecture ne doit pas expirer pendant BLMOVE (reserve bloque 5 s) : sinon une tâche peut être perdue en « en cours »."""
    from mam import queue as queue_mod

    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    queue_mod.get_queue.cache_clear()
    try:
        kwargs = queue_mod.get_queue().r.connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] is not None and kwargs["socket_timeout"] > 5
    finally:
        queue_mod.get_queue.cache_clear()


def test_deadline_left_without_a_task_is_dropped(q, monkeypatch):
    """Échéance posée juste après la fin de la tâche : la page Activité signalait à vie une tâche « sans nouvelles »."""
    q.enqueue("derive", "proxy", "a1")
    q.reserve("derive", 0.1)
    q.r.hset("mam:q:derive:deadlines", '{"asset_id": "disparu"}', 1.0)
    assert q.overview("derive")["stale"] == 1
    assert q.recover_stale("derive") == 0
    assert q.overview("derive")["stale"] == 0 and q.r.hlen("mam:q:derive:deadlines") == 1      # la vraie tâche reste


def test_background_tasks_wait_but_always_progress(q):
    """Subclips en nombre : le média déposé passe devant, sans arrêter les tâches de fond (une sur LOW_SHARE)."""
    for i in range(20):
        q.enqueue("derive", "proxy", f"clip{i}", low=True)
    assert not q.enqueue("derive", "proxy", "clip3")                    # anti-doublon commun aux deux files
    for i in range(8):
        q.enqueue("derive", "proxy", f"media{i}")
    assert q.waiting("derive") == q.stats("derive")["pending"] == q.overview("derive")["pending"] == 28
    order = [q.reserve("derive", 0.01).asset_id for _ in range(28)]
    assert order[:10] == ["media0", "media1", "media2", "media3", "clip0", "media4", "media5", "media6", "media7", "clip1"]
    assert order[10:] == [f"clip{i}" for i in range(2, 20)]


def test_background_task_retry_and_priority(q):
    for a in ("c1", "c2", "c3"):
        q.enqueue("derive", "proxy", a, low=True)
    q.enqueue("derive", "proxy", "media")
    assert q.prioritize("derive", "proxy", "c3", 0)                     # sans priorité : reste une tâche de fond
    assert q.prioritize("derive", "proxy", "c2", 3)                     # priorité demandée : devant le média déposé
    assert q.reserve("derive", 0.01).asset_id == "c2"
    assert q.reserve("derive", 0.01).asset_id == "media"
    task = q.reserve("derive", 0.01)
    assert task.asset_id == "c1" and task.low and q.fail(task, "panne") is True
    q.enqueue("derive", "proxy", "media2")
    assert q.reserve("derive", 0.01).asset_id == "media2"               # le nouvel essai reste une tâche de fond
    assert {q.reserve("derive", 0.01).asset_id for _ in range(2)} == {"c1", "c3"}
    assert q.reserve("derive", 0.01) is None
