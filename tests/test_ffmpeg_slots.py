"""Limite globale des conteneurs FFmpeg (Redis) : 24 au maximum par serveur, réductible, protection contre la
surcharge, baux qui expirent (arrêt brutal d'un worker), concurrence réelle entre fils."""
import threading
import time

import fakeredis
import pytest

from mam.ffmpeg_slots import ABSOLUTE_MAX, KEY, SlotPool, effective_limit, parse_memory

GB = 1024 ** 3


def test_parse_memory():
    assert parse_memory("768m") == 768 * 1024 ** 2 and parse_memory("1g") == GB and parse_memory("2048") == 2048


@pytest.mark.parametrize("configured,expected", [(2, 2), (8, 8), (12, 12), (24, 24), (25, 24), (100, 24), (0, 1), (-3, 1)])
def test_limit_never_above_24(configured, expected):
    assert effective_limit(configured) == expected


def test_limit_reduced_by_server_resources():
    # Serveur de déploiement : 4 vCPU, 7,6 Go ; conteneurs de 1 vCPU / 768 Mo
    assert effective_limit(8, 768 * 1024 ** 2, 1.0, int(7.6 * GB), 4) == 4      # borné par les CPU
    assert effective_limit(8, 2 * GB, 0.5, 4 * GB, 16) == 1                      # borné par la mémoire (80 %)
    assert effective_limit(2, 768 * 1024 ** 2, 1.0, int(7.6 * GB), 4) == 2      # la configuration reste plus basse
    assert effective_limit(8, 512 * 1024 ** 2, 0.5, 64 * GB, 64) == 8             # gros serveur : la configuration
    assert effective_limit(30, 512 * 1024 ** 2, 0.5, 64 * GB, 64) == 24 == ABSOLUTE_MAX
    assert effective_limit(12, 1250 * 1024 ** 2, 2.0, 32 * GB, 24) == 12           # worker 12 cœurs / 24 fils
    assert effective_limit(24, 1250 * 1024 ** 2, 2.0, 32 * GB, 24, nodes=2) == 12  # total de deux workers : 12 chacun


def test_pool_rejects_limit_above_24():
    with pytest.raises(ValueError):
        SlotPool(fakeredis.FakeRedis(), 25)
    assert SlotPool(fakeredis.FakeRedis(), 24).limit == 24


def test_acquire_until_limit_then_release():
    pool = SlotPool(fakeredis.FakeRedis(), 2)
    a, b = pool.try_acquire(), pool.try_acquire()
    assert a and b and pool.try_acquire() is None and pool.active() == 2
    pool.release(a)
    assert pool.try_acquire() is not None


def test_stopping_service_gives_its_places_back_at_once():
    r = fakeredis.FakeRedis()
    stopping, other = SlotPool(r, 3), SlotPool(r, 3)
    stopping.try_acquire(), stopping.try_acquire("live"), other.try_acquire()
    assert stopping.release_all() == 2 and other.active() == 1 and stopping.release_all() == 0


def test_limit_shared_by_several_workers():
    """Deux workers (deux pools) sur le même Redis : la limite est globale, pas par worker."""
    r = fakeredis.FakeRedis()
    w1, w2 = SlotPool(r, 3), SlotPool(r, 3)
    got = [w1.try_acquire(), w2.try_acquire(), w1.try_acquire(), w2.try_acquire()]
    assert sum(t is not None for t in got) == 3


def test_expired_lease_frees_the_slot():
    """Worker arrêté brutalement (aucune libération) : sa place revient à l'expiration du bail."""
    pool = SlotPool(fakeredis.FakeRedis(), 1, lease_seconds=1)
    assert pool.try_acquire() is not None and pool.try_acquire() is None
    time.sleep(1.2)
    assert pool.try_acquire() is not None


def test_hold_renews_lease_and_releases():
    r = fakeredis.FakeRedis()
    pool = SlotPool(r, 1, lease_seconds=1)
    token = pool.try_acquire()
    with pool.hold(token):
        time.sleep(1.5)                       # plus long que le bail : renouvelé par le battement
        assert pool.try_acquire() is None
    assert r.zcard(KEY) == 0                  # libéré à la sortie


def test_hold_releases_on_error():
    pool = SlotPool(fakeredis.FakeRedis(), 1)
    token = pool.try_acquire()
    with pytest.raises(RuntimeError):
        with pool.hold(token):
            raise RuntimeError("échec du job")
    assert pool.active() == 0


def test_concurrency_never_exceeds_limit_under_contention():
    pool = SlotPool(fakeredis.FakeRedis(), 3)
    lock, current, peak, done = threading.Lock(), [0], [0], []

    def worker():
        for _ in range(5):
            token = None
            while token is None:
                token = pool.try_acquire()
                if token is None:
                    time.sleep(0.005)
            with pool.hold(token):
                with lock:
                    current[0] += 1
                    peak[0] = max(peak[0], current[0])
                time.sleep(0.01)
                with lock:
                    current[0] -= 1
            done.append(1)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(done) == 50 and peak[0] == 3


def test_local_runner_also_uses_global_slot_limit(monkeypatch):
    """FFmpeg dans le worker (FFMPEG_RUNNER=local) : limite globale Redis, jamais plus de 12, même configurée plus haut."""
    import fakeredis
    from mam.config import Settings
    from mam.queue import TaskQueue
    from mam.transcoder.ffmpeg import Profile
    from mam.transcoder.worker import _local_mode
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    for configured, expected in (("3", 3), ("30", 24)):
        monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", configured)
        monkeypatch.setenv("FFMPEG_CONCURRENCY", "4")
        _, slots, threads = _local_mode(Settings(), q, Profile(), storage=object(), session_factory=lambda: None)
        assert slots.limit == expected and threads == 4
    # deux « réplicas » (deux pools sur le même Redis) : 24 places au total, pas 48
    a, b = (_local_mode(Settings(), q, Profile(), storage=object(), session_factory=lambda: None)[1] for _ in range(2))
    tokens = [t for t in (a.try_acquire() if i % 2 else b.try_acquire() for i in range(40)) if t]
    assert len(tokens) == 24


def test_idle_workers_hold_no_slot_so_other_requesters_get_one():
    """Régression : les fils d'un worker prenaient une place avant d'attendre une tâche et la gardaient ; avec autant
    de fils que de places, un autre demandeur (envoi « Send to ») n'en obtenait jamais. Inoccupés, ils n'en gardent aucune."""
    from mam.queue import TaskQueue
    from mam.runner import run_workers
    r = fakeredis.FakeRedis(decode_responses=True)
    queue = TaskQueue(r, 3, 60, 3600)
    pool = SlotPool(r, 3)
    stop = threading.Event()
    handled = []
    t = threading.Thread(target=run_workers, args=(queue, "derive", lambda task: handled.append(task.asset_id)),
                         kwargs={"concurrency": 3, "stop": stop, "slots": pool}, daemon=True)
    import signal as _signal
    orig = _signal.signal
    _signal.signal = lambda *a, **k: None                   # run_workers hors du fil principal (test)
    try:
        t.start()
        time.sleep(1.5)
        assert pool.active() == 0                                    # 3 fils inoccupés : aucune place prise
        tokens = [pool.try_acquire() for _ in range(3)]
        assert all(tokens)                                           # un autre demandeur obtient les 3 places
        for tok in tokens:
            pool.release(tok)
        queue.enqueue("derive", "proxy", "a-1")                      # une tâche arrive : elle est traitée
        for _ in range(50):
            if handled and pool.active() == 0:
                break
            time.sleep(0.1)
        assert handled == ["a-1"] and pool.active() == 0             # place rendue après le traitement
    finally:
        stop.set()
        t.join(timeout=5)
        _signal.signal = orig


# --- Quota des proxys en direct (test de charge : 2 ingest prenaient les 2 places et bloquaient tout le reste) ------

def test_live_quota_keeps_one_slot_for_other_jobs():
    from mam.ffmpeg_slots import LIVE_KEY, live_quota
    assert [live_quota(n) for n in (1, 2, 4, 8)] == [1, 1, 3, 7]
    assert live_quota(4, 2) == 2 and live_quota(4, 9) == 3 and live_quota(4, 0) == 3     # FFMPEG_LIVE_MAX : réduit seulement
    r = fakeredis.FakeRedis()
    pool = SlotPool(r, 4)
    live = [pool.try_acquire("live") for _ in range(4)]
    assert all(live[:3]) and live[3] is None                            # 3 proxys en direct au plus sur 4 places
    other = pool.try_acquire()
    assert other is not None and pool.try_acquire() is None             # la 4e place reste aux autres traitements
    assert r.zcard(LIVE_KEY) == 3 and pool.active() == 4
    pool.release(live[0])
    assert r.zcard(LIVE_KEY) == 2 and pool.try_acquire("live") is not None
    assert pool.renew(live[1]) and pool.renew(other)


def test_live_lease_expiry_frees_quota():
    from mam.ffmpeg_slots import LIVE_KEY
    r = fakeredis.FakeRedis()
    pool = SlotPool(r, 2, lease_seconds=1)
    assert pool.try_acquire("live") and pool.try_acquire("live") is None
    time.sleep(1.2)
    assert pool.try_acquire("live") is not None and r.zcard(LIVE_KEY) == 1


def test_short_jobs_never_starved_by_long_live_jobs():
    """Deux proxys en direct longs (toute la réception) et des vignettes en file, 2 places : les vignettes sont
    traitées pendant que les proxys en direct tournent, au lieu d'attendre la fin de la réception."""
    from mam.queue import TaskQueue
    from mam.runner import run_workers
    r = fakeredis.FakeRedis(decode_responses=True)
    queue = TaskQueue(r, 3, 60, 3600)
    pool = SlotPool(r, 2)
    stop, release_live = threading.Event(), threading.Event()
    done, running_live = [], []

    def handle(task):
        if task.type == "live":
            running_live.append(task.asset_id)
            release_live.wait(10)                                   # job long : toute la réception
        done.append((task.type, task.asset_id))
    queue.enqueue("derive-live", "live", "rec-1")
    queue.enqueue("derive-live", "live", "rec-2")
    for i in range(3):
        queue.enqueue("derive", "thumbnail", f"a-{i}")
    import signal as _signal
    orig = _signal.signal
    _signal.signal = lambda *a, **k: None
    t = threading.Thread(target=run_workers, args=(queue, "derive", handle),
                         kwargs={"concurrency": 2, "stop": stop, "slots": pool, "live_queue": "derive-live"}, daemon=True)
    try:
        t.start()
        for _ in range(80):
            if sum(1 for k, _ in done if k == "thumbnail") == 3:
                break
            time.sleep(0.1)
        thumbs = [a for k, a in done if k == "thumbnail"]
        assert len(running_live) == 1 and sorted(thumbs) == ["a-0", "a-1", "a-2"]   # 1 live (quota), vignettes servies
        assert queue.waiting("derive-live") == 1                                     # le 2e live attend son tour
        release_live.set()
        for _ in range(80):
            if len(running_live) == 2 and sum(1 for k, _ in done if k == "live") == 2:
                break
            time.sleep(0.1)
        assert sorted(running_live) == ["rec-1", "rec-2"]                            # puis le 2e live démarre
    finally:
        release_live.set()
        stop.set()
        t.join(timeout=5)
        _signal.signal = orig


def test_live_queue_served_first_within_quota():
    """Le direct n'attend pas : un proxy en direct passe devant une file chargée tant que son quota le permet."""
    from mam.queue import TaskQueue
    from mam.runner import run_workers
    r = fakeredis.FakeRedis(decode_responses=True)
    queue = TaskQueue(r, 3, 60, 3600)
    pool = SlotPool(r, 4)
    for i in range(10):
        queue.enqueue("derive", "proxy", f"p-{i}")
    queue.enqueue("derive-live", "live", "rec")
    order, stop = [], threading.Event()
    import signal as _signal
    orig = _signal.signal
    _signal.signal = lambda *a, **k: None
    t = threading.Thread(target=run_workers, args=(queue, "derive", lambda task: order.append(task.asset_id)),
                         kwargs={"concurrency": 1, "stop": stop, "slots": pool, "live_queue": "derive-live"}, daemon=True)
    try:
        t.start()
        for _ in range(80):
            if len(order) == 11:
                break
            time.sleep(0.05)
        assert order[0] == "rec" and len(order) == 11
    finally:
        stop.set()
        t.join(timeout=5)
        _signal.signal = orig


# --- Plusieurs nœuds FFmpeg (Swarm) : limite globale + limite par nœud -------------------------------------------

def test_several_nodes_share_the_global_limit_and_each_keeps_its_own():
    r = fakeredis.FakeRedis()
    a = SlotPool(r, 8, node="wrk1", node_limit=3)                  # petit worker : 3 places au plus
    b = SlotPool(r, 8, node="wrk2", node_limit=6)
    got_a = [t for t in (a.try_acquire() for _ in range(5)) if t]
    got_b = [t for t in (b.try_acquire() for _ in range(8)) if t]
    assert len(got_a) == 3 and len(got_b) == 5                     # wrk1 borné à 3 ; total borné à 8
    assert a.active() == 8 and b.try_acquire() is None and a.try_acquire() is None
    b.release(got_b[0])
    assert a.try_acquire() is None                                 # wrk1 déjà à sa limite de nœud
    assert b.try_acquire()                                         # la place libérée revient à wrk2


def test_global_limit_kept_whatever_the_number_of_nodes():
    r = fakeredis.FakeRedis()
    pools = [SlotPool(r, 12, node=f"wrk{i}", node_limit=12) for i in range(4)]
    tokens = [t for p in pools for t in (p.try_acquire() for _ in range(12)) if t]
    assert len(tokens) == 12 and r.zcard(KEY) == 12


def test_node_lease_expires_with_the_global_one():
    r = fakeredis.FakeRedis()
    a = SlotPool(r, 8, node="wrk1", node_limit=1, lease_seconds=1)
    assert a.try_acquire() and a.try_acquire() is None
    time.sleep(1.2)                                                # worker arrêté brutalement : bail expiré
    assert a.try_acquire()


def test_node_limit_validated_and_bounded_by_global():
    with pytest.raises(ValueError):
        SlotPool(fakeredis.FakeRedis(), 8, node="wrk1", node_limit=25)
    assert SlotPool(fakeredis.FakeRedis(), 2, node="wrk1", node_limit=6).node_limit == 2
    assert SlotPool(fakeredis.FakeRedis(), 8, node="wrk1", node_limit=3).live_limit == 2   # quota sur le nœud


# --- Attente du lanceur : la place est rendue (test de charge : workflows bloqués 16 min par des proxys en attente) --

def test_pause_gives_the_slot_back_then_takes_one_again():
    pool = SlotPool(fakeredis.FakeRedis(), 1, lease_seconds=1)
    with pool.pause():                                              # aucune place tenue : sans effet
        assert pool.active() == 0
    with pool.hold(pool.try_acquire()):
        with pool.pause():
            other = pool.try_acquire()
            assert other is not None                                # la place sert à un autre traitement
            time.sleep(0.5)                                         # battement pendant l'attente : rien n'est repris
            pool.release(other)
        assert pool.active() == 1 and pool.try_acquire() is None
        time.sleep(1.5)
        assert pool.active() == 1                                   # nouveau bail bien renouvelé
    assert pool.active() == 0


def test_proxies_waiting_for_a_gpu_place_never_block_the_other_jobs():
    """File de proxys sans fin et GPU plein : un travail de workflow obtient une place FFmpeg tout de suite."""
    import signal as _signal

    from mam.queue import TaskQueue
    from mam.runner import run_workers
    from mam.transcoder.remote import LauncherBusy
    from mam.transcoder.worker import Transcoder
    r = fakeredis.FakeRedis(decode_responses=True)
    queue, pool = TaskQueue(r, 3, 60, 3600), SlotPool(r, 3)
    for i in range(20):
        queue.enqueue("derive", "proxy", f"p-{i}")
    gpu_free, stop, waiting = threading.Event(), threading.Event(), threading.Semaphore(0)

    def ffmpeg(args, timeout, **kw):
        if not gpu_free.is_set():
            waiting.release()
            raise LauncherBusy("capacité GPU atteinte")
    t = Transcoder(None, None, queue, None, ffmpeg=ffmpeg)
    t.slots, t.sleep, done = pool, lambda s: time.sleep(0.2), []

    def handle(task):
        t._ff("proxy", [], 10)
        done.append(task.asset_id)
    orig, _signal.signal = _signal.signal, lambda *a, **k: None
    worker = threading.Thread(target=run_workers, args=(queue, "derive", handle),
                              kwargs={"concurrency": 3, "stop": stop, "slots": pool}, daemon=True)
    try:
        worker.start()
        for _ in range(3):
            assert waiting.acquire(timeout=5)                       # les 3 fils attendent le GPU
        for _ in range(5):                                          # à chaque fois, et pas seulement au premier essai
            limit, token = time.monotonic() + 3, None
            while token is None and time.monotonic() < limit:
                token = pool.try_acquire()
                time.sleep(0.02)
            assert token, "aucune place : les proxys en attente les gardent toutes"
            pool.release(token)
        gpu_free.set()
        limit = time.monotonic() + 20
        while len(done) < 20 and time.monotonic() < limit:
            time.sleep(0.05)
        assert len(done) == 20
    finally:
        gpu_free.set()
        stop.set()
        worker.join(timeout=5)
        _signal.signal = orig
    assert pool.active() == 0
