"""Plusieurs nœuds FFmpeg (Swarm, `scripts/install.sh --worker A --worker B`) : chaque transcoder applique la limite
du cluster (8 au plus) et celle de son nœud ; seul le transcoder du nœud de l'ingest lit les proxys en direct."""
import signal as _signal
import threading
import time

import fakeredis

from mam.ffmpeg_slots import KEY, SlotPool
from mam.queue import TaskQueue
from mam.runner import run_workers
from mam.transcoder import worker as tw


def _run(queue, pool, live_queue, handled, stop):
    return threading.Thread(target=run_workers, args=(queue, "derive", lambda t: handled.append((t.type, t.asset_id))),
                            kwargs={"concurrency": 2, "stop": stop, "slots": pool, "live_queue": live_queue}, daemon=True)


def test_only_the_ingest_node_transcoder_takes_live_proxies():
    r = fakeredis.FakeRedis(decode_responses=True)
    queue = TaskQueue(r, 3, 60, 3600)
    queue.enqueue("derive-live", "live", "rec-1")
    for i in range(6):
        queue.enqueue("derive", "proxy", f"a-{i}")
    on_ingest, elsewhere, stop = [], [], threading.Event()
    orig = _signal.signal
    _signal.signal = lambda *a, **k: None                       # run_workers hors du fil principal (test)
    threads = [_run(queue, SlotPool(r, 8, node="wrk1", node_limit=4), "derive-live", on_ingest, stop),
               _run(queue, SlotPool(r, 8, node="wrk2", node_limit=4), None, elsewhere, stop)]
    try:
        threads[1].start()                                       # le nœud sans ingest démarre en premier…
        time.sleep(0.5)
        threads[0].start()
        for _ in range(100):
            if len(on_ingest) + len(elsewhere) == 7:
                break
            time.sleep(0.05)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=5)
        _signal.signal = orig
    assert ("live", "rec-1") in on_ingest                        # … mais ne prend jamais le direct
    assert all(kind == "proxy" for kind, _ in elsewhere) and elsewhere
    assert len(on_ingest) + len(elsewhere) == 7 and r.zcard(KEY) == 0   # toutes les places rendues


class _Runner:
    def __init__(self, *a, **k):
        pass

    def capacity(self):
        return {"effective_limit": 3, "gpu_limit": 0, "configured": 8, "container_cpus": 1.5, "host_cpus": 6}

    def workspace(self):
        raise AssertionError

    nvenc_status = opencl_status = workspace


def _docker_mode(monkeypatch, **env):
    from mam import config
    for k, v in {"LAUNCHER_TOKEN": "t" * 40, **env}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("mam.transcoder.remote.LauncherRunner", _Runner)
    monkeypatch.setattr(tw, "Transcoder", lambda *a, **k: object())
    monkeypatch.setattr(tw, "get_storage", lambda: None)
    monkeypatch.setattr(tw.accel, "publish_resources", lambda *a, **k: None)
    monkeypatch.setattr(tw.accel, "publisher", lambda *a, **k: None)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 3, 60, 3600)
    return tw._docker_mode(config.get_settings(), queue, None)


def test_transcoder_on_a_named_node_uses_cluster_and_node_limits(monkeypatch):
    _, pool, threads = _docker_mode(monkeypatch, MAM_NODE="wrk2")
    assert (pool.limit, pool.node, pool.node_limit, threads) == (8, "wrk2", 3, 3)


def test_single_ffmpeg_node_unchanged(monkeypatch):
    monkeypatch.delenv("MAM_NODE", raising=False)
    _, pool, threads = _docker_mode(monkeypatch)
    assert (pool.limit, pool.node, threads) == (3, None, 3)     # Compose et Swarm à un nœud FFmpeg : comme avant


def test_new_places_wait_for_the_restarted_launcher(monkeypatch):
    """Places changées : le transcoder démarré avant le nouveau lanceur l'attend, au lieu de garder les anciennes."""
    import itertools

    from mam.transcoder.nvenc import NvencStatus
    monkeypatch.delenv("MAM_NODE", raising=False)
    answers = [4, 4, 6]
    base = {"effective_limit": 4, "configured": 4, "container_cpus": 1, "host_cpus": 4}
    monkeypatch.setattr(_Runner, "capacity", lambda self: {**base, "gpu_limit": answers[0], "gpu_configured": answers.pop(0)})
    monkeypatch.setattr(_Runner, "nvenc_status", lambda self: NvencStatus(True, "ok", 0))
    waits = []
    monkeypatch.setattr(tw.time, "sleep", waits.append)
    _, pool, threads = _docker_mode(monkeypatch, FFMPEG_MAX_CONTAINERS="4", FFMPEG_MAX_GPU_CONTAINERS="6")
    assert (pool.limit, threads, [w for w in waits if w == 5]) == (10, 10, [5, 5])
    # Lanceur jamais mis à jour : ses places sont utilisées, sans attendre plus de 3 min.
    clock = itertools.count(0, 100)
    monkeypatch.setattr(tw.time, "monotonic", lambda: next(clock))
    answers[:] = [4] * 5
    _, pool, _ = _docker_mode(monkeypatch, FFMPEG_MAX_CONTAINERS="4", FFMPEG_MAX_GPU_CONTAINERS="6")
    assert pool.limit == 8
    assert not tw.outdated_capacity({"configured": 3, "gpu_configured": 0}, {}) and not tw.outdated_capacity({"gpu_limit": 0}, {"FFMPEG_MAX_CONTAINERS": "4"})


def test_each_worker_brings_its_own_gpu_places(monkeypatch):
    """Deux workers 12 cœurs + carte : 24 places CPU au total, 8 places GPU chacun ; les briques suivent les places CPU."""
    from mam.transcoder.nvenc import NvencStatus
    monkeypatch.setattr(_Runner, "capacity", lambda self: {"effective_limit": 12, "configured": 24, "gpu_limit": 8, "gpu_configured": 8,
                                                          "container_cpus": 2, "host_cpus": 24})
    monkeypatch.setattr(_Runner, "nvenc_status", lambda self: NvencStatus(True, "ok", 0))
    _, pool, threads = _docker_mode(monkeypatch, MAM_NODE="wrk1", FFMPEG_NODES="2", FFMPEG_MAX_CONTAINERS="24", FFMPEG_MAX_GPU_CONTAINERS="8")
    assert (pool.limit, pool.node_limit, threads) == (40, 20, 20)
    assert (tw.media_threads(None, pool), tw.media_threads(4, pool), tw.media_threads(0, pool)) == (12, 4, 0)


def test_workflow_bricks_at_once_auto_or_chosen(monkeypatch):
    from mam import config
    for value, expected in (("", None), ("auto", None), ("0", 0), ("6", 6)):
        monkeypatch.setenv("WORKFLOW_MEDIA_CONCURRENCY", value)
        assert config.get_settings().workflow_media_concurrency == expected


def test_live_proxies_disabled_by_setting(monkeypatch):
    from mam import config
    monkeypatch.setenv("TRANSCODER_LIVE", "0")
    assert config.get_settings().transcoder_live is False
    monkeypatch.delenv("TRANSCODER_LIVE")
    assert config.get_settings().transcoder_live is True
