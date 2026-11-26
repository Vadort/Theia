"""Limite globale des conteneurs FFmpeg (Redis) : 8 au maximum, réductible, protection contre la
surcharge, baux qui expirent (arrêt brutal d'un worker), concurrence réelle entre fils."""
import threading
import time

import fakeredis
import pytest

from mam.ffmpeg_slots import ABSOLUTE_MAX, KEY, SlotPool, effective_limit, parse_memory

GB = 1024 ** 3


def test_parse_memory():
    assert parse_memory("768m") == 768 * 1024 ** 2 and parse_memory("1g") == GB and parse_memory("2048") == 2048


@pytest.mark.parametrize("configured,expected", [(2, 2), (8, 8), (9, 8), (100, 8), (0, 1), (-3, 1)])
def test_limit_never_above_8(configured, expected):
    assert effective_limit(configured) == expected


def test_limit_reduced_by_server_resources():
    # Serveur de déploiement : 4 vCPU, 7,6 Go ; conteneurs de 1 vCPU / 768 Mo
    assert effective_limit(8, 768 * 1024 ** 2, 1.0, int(7.6 * GB), 4) == 4      # borné par les CPU
    assert effective_limit(8, 2 * GB, 0.5, 4 * GB, 16) == 1                      # borné par la mémoire (80 %)
    assert effective_limit(2, 768 * 1024 ** 2, 1.0, int(7.6 * GB), 4) == 2      # la configuration reste plus basse
    assert effective_limit(8, 512 * 1024 ** 2, 0.5, 64 * GB, 64) == ABSOLUTE_MAX  # gros serveur : jamais plus de 8


def test_pool_rejects_limit_above_8():
    with pytest.raises(ValueError):
        SlotPool(fakeredis.FakeRedis(), 9)


def test_acquire_until_limit_then_release():
    pool = SlotPool(fakeredis.FakeRedis(), 2)
    a, b = pool.try_acquire(), pool.try_acquire()
    assert a and b and pool.try_acquire() is None and pool.active() == 2
    pool.release(a)
    assert pool.try_acquire() is not None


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
    """Kubernetes (FFmpeg dans les pods transcoder) : limite globale Redis, jamais plus de 8, même configurée plus haut."""
    import fakeredis
    from mam.config import Settings
    from mam.queue import TaskQueue
    from mam.transcoder.ffmpeg import Profile
    from mam.transcoder.worker import _local_mode
    q = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    for configured, expected in (("3", 3), ("20", 8)):
        monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", configured)
        monkeypatch.setenv("FFMPEG_CONCURRENCY", "4")
        _, slots, threads = _local_mode(Settings(), q, Profile(), storage=object(), session_factory=lambda: None)
        assert slots.limit == expected and threads == 4
    # deux « réplicas » (deux pools sur le même Redis) : 8 places au total, pas 16
    a, b = (_local_mode(Settings(), q, Profile(), storage=object(), session_factory=lambda: None)[1] for _ in range(2))
    tokens = [t for t in (a.try_acquire() if i % 2 else b.try_acquire() for i in range(12)) if t]
    assert len(tokens) == 8
