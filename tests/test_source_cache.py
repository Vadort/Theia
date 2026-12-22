"""Sources gardées entre les briques (mam.workflows.source_cache)."""
import os
import threading
import time

from mam.workflows import media
from mam.workflows.source_cache import SourceCache
from tests.test_workflow_media import media_world  # noqa: F401
from tests.test_workflows import world  # noqa: F401


class Store:
    def __init__(self, data=b"x" * 100):
        self.data, self.reads = data, 0

    def __call__(self, f):
        self.reads += 1
        f.write(self.data)


def cache(tmp_path, max_bytes=1000, **kw):
    return SourceCache(str(tmp_path), max_bytes, **{"min_bytes": 1, "free_bytes": lambda p: 10 ** 15, **kw})


def test_copied_once_then_linked_and_read_again_when_it_changes(tmp_path):
    c, s = cache(tmp_path), Store()
    a, b, d = (str(tmp_path / n) for n in "abd")
    assert c.fetch("k", "v1", 100, a, s) is False and c.fetch("k", "v1", 100, b, s) is True
    assert s.reads == 1 and os.path.samefile(a, b) and os.stat(a).st_mode & 0o777 == 0o444
    s.data = b"y" * 100
    assert c.fetch("k", "v2", 100, d, s) is False and open(d, "rb").read() == s.data and open(a, "rb").read() == b"x" * 100


def test_size_limit_idle_time_and_free_space(tmp_path):
    c, s = cache(tmp_path, max_bytes=250), Store()
    for i in range(3):
        c.fetch(f"k{i}", "v", 100, str(tmp_path / f"o{i}"), s)
        time.sleep(0.02)
    assert c.purge() == 200                                         # la plus ancienne est partie…
    assert open(tmp_path / "o0", "rb").read() == s.data             # … sans gêner le job qui la lit
    c.idle_seconds = 0
    assert c.purge() == 0 and os.listdir(c.root) == []
    full = cache(tmp_path, free_bytes=lambda p: 0)
    big = cache(tmp_path, max_bytes=50)
    for n, x in (("p", full), ("q", big)):                          # disque plein, fichier trop gros : copie simple
        assert x.fetch("k", "v", 100, str(tmp_path / n), s) is False and open(tmp_path / n, "rb").read() == s.data
        assert os.listdir(x.root) == []


def test_failed_or_truncated_copy_is_never_kept(tmp_path):
    c = cache(tmp_path)

    def broken(f):
        f.write(b"x" * 10)
        raise OSError("réseau")
    try:
        c.fetch("k", "v", 100, str(tmp_path / "a"), broken)
        raise AssertionError("erreur attendue")
    except OSError:
        pass
    assert os.listdir(c.root) == [] and not (tmp_path / "a").exists() and c._keys == {}
    c.fetch("k", "v", 100, str(tmp_path / "b"), Store(b"court"))
    assert open(tmp_path / "b", "rb").read() == b"court" and os.listdir(c.root) == []


def test_bricks_asking_together_copy_only_once(tmp_path):
    c, s = cache(tmp_path), Store()

    def slow(f):
        time.sleep(0.2)
        s(f)
    ts = [threading.Thread(target=c.fetch, args=("k", "v", 100, str(tmp_path / f"o{i}"), slow)) for i in range(5)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert s.reads == 1 and all(open(tmp_path / f"o{i}", "rb").read() == s.data for i in range(5)) and c._keys == {}


def test_runner_uses_it_except_for_private_copies(media_world, tmp_path):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    reads = []

    class Storage:
        def version(self, key):
            return "etag", 100

        def download(self, key, f):
            reads.append(key)
            f.write(b"x" * 100)
    r = media.MediaRunner(Session, Storage(), str(tmp), require_mount=False, source_cache=cache(tmp_path))
    r._step = lambda *a, **k: None
    for n in "ab":
        r._fetch("j", "originals/1", str(tmp_path / n))
    assert reads == ["originals/1"]
    r._fetch("j", "originals/1", str(tmp_path / "script"), shared=False)
    assert len(reads) == 2 and os.access(tmp_path / "script", os.W_OK) and not os.path.samefile(tmp_path / "a", tmp_path / "script")
