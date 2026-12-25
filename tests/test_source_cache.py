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


def test_produced_file_is_kept_for_the_next_brick(tmp_path):
    c, s = cache(tmp_path), Store()
    (tmp_path / "job").mkdir()
    out = tmp_path / "job" / "output.mp4"
    out.write_bytes(b"z" * 100)
    assert c.keep("workflow/1", "v", 100, str(out)) is True
    out.unlink()                                                    # dossier du job supprimé : le fichier gardé reste
    assert c.fetch("workflow/1", "v", 100, str(tmp_path / "next"), s) is True and s.reads == 0
    assert (tmp_path / "next").read_bytes() == b"z" * 100
    out.write_bytes(b"z" * 100)
    assert c.keep("workflow/2", "v", 99, str(out)) is False         # taille différente du stockage : pas gardé
    assert cache(tmp_path, max_bytes=50).keep("workflow/3", "v", 100, str(out)) is False


def test_cache_gives_its_space_back_to_a_job(tmp_path):
    free = [100]
    c = cache(tmp_path, min_free_bytes=0, free_bytes=lambda p: free[0] + 100 * (2 - len(os.listdir(tmp_path / ".sources"))))
    for i in range(2):
        c.fetch(f"k{i}", "v", 100, str(tmp_path / f"o{i}"), Store())
        time.sleep(0.02)
    assert c.release(200) == 200 and len(os.listdir(c.root)) == 1   # juste ce qu'il faut, la plus ancienne d'abord


def test_runner_keeps_what_it_uploads_and_never_fails_for_it(media_world, tmp_path):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    objects, broken = {}, []

    class Storage:
        def put(self, key, f, mime):
            objects[key] = f.read()

        def version(self, key):
            if broken:
                raise OSError("réseau")
            return "etag", len(objects[key])

        def download(self, key, f):
            raise AssertionError("aucun transfert attendu")
    r = media.MediaRunner(Session, Storage(), str(tmp), require_mount=False, source_cache=cache(tmp_path))
    r._step = lambda *a, **k: None
    out = tmp_path / "output.mp4"
    out.write_bytes(b"v" * 100)
    with open(out, "rb") as f:
        r._put("j", "workflow/1", f, "video/mp4", keep=str(out))
    r._fetch("j", "workflow/1", str(tmp_path / "next"))
    assert (tmp_path / "next").read_bytes() == b"v" * 100
    broken.append(1)
    with open(out, "rb") as f:
        r._put("j", "workflow/2", f, "video/mp4", keep=str(out))
    assert "workflow/2" in objects


def test_original_on_a_network_storage_is_versioned_from_its_file(tmp_path):
    """RoutingStorage renvoyait cette demande au stockage objet : introuvable, toutes les briques échouaient."""
    import uuid

    from mam.storages.files import RoutingStorage, external_key
    sid = uuid.uuid4()
    path = tmp_path / "mnt" / str(sid) / "rushes" / "a.mxf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"1" * 100)

    class S3:
        def version(self, key):
            assert key == "originals/1", "clé réseau envoyée au stockage objet"
            return "etag", 5
    store = RoutingStorage(S3(), str(tmp_path / "mnt"), require_mount=False)
    key = external_key(sid, "rushes/a.mxf")
    before = store.version(key)
    assert before[1] == 100 and store.version("originals/1") == ("etag", 5)
    c = cache(tmp_path)
    for n in "ab":
        c.fetch(key, *before, str(tmp_path / n), lambda f: store.download(key, f))
    assert os.path.samefile(tmp_path / "a", tmp_path / "b") and not os.path.samefile(tmp_path / "a", path)
    path.write_bytes(b"2" * 100)
    os.utime(path, ns=(1, 1))
    assert store.version(key)[0] != before[0]


STEREO = [{"codec_type": "audio", "channels": 2, "sample_rate": "48000"}]


def test_loudness_is_measured_once_per_file_version(tmp_path, monkeypatch):
    from mam.workflows import source_cache as sc
    c, full = cache(tmp_path), {"integrated": -30.0, "true_peak": -1.0}
    c.remember("k", "v1", "stereo", full)
    assert c.measure("k", "v1", "stereo") == full and c.measure("k", "v2", "stereo") is None     # fichier remplacé : à refaire
    c.remember("k", "v1", "main", {"integrated": None})
    c.remember("k", "", "stereo", full)
    assert c.measure("k", "v1", "main") is None and c.measure("k", "", "stereo") is None
    monkeypatch.setattr(sc, "MAX_MEASURES", 2)
    c.remember("a", "v", "main", full)
    c.remember("b", "v", "main", full)
    assert len(c._measures) == 2 and c.measure("k", "v1", "stereo") is None
    # Piste stéréo 48 kHz : même calcul pour les deux briques ; sinon chacune garde sa mesure.
    assert sc.loudness_name({"streams": STEREO}, "main") == sc.loudness_name({"streams": STEREO}, "first") == "stereo"
    for other in ({"channels": 1}, {"channels": 6}, {"sample_rate": "44100"}):
        assert sc.loudness_name({"streams": [{**STEREO[0], **other}]}, "main") == "main"


def test_bricks_reuse_the_loudness_except_for_subclips(media_world, tmp_path):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world

    class Storage:
        def version(self, key):
            return "etag", 100

        def download(self, key, f):
            f.write(b"x" * 100)
    c, ran = cache(tmp_path), []
    r = media.MediaRunner(Session, Storage(), str(tmp), require_mount=False, source_cache=c,
                          probe=lambda *a: {"streams": STEREO, "format": {"duration": "10"}})
    r._step = lambda *a, **k: None

    def ff(job_id, args, *a):
        ran.append(args)
        with open(args[args.index("-af") + 1].rsplit("file=", 1)[1], "w") as f:
            f.write("lavfi.r128.I=-20.0\nlavfi.r128.LRA=5.0\nlavfi.r128.true_peak=0.5\n")
    r._ff = ff
    p = {"source_key": "originals/1", "measure": "loudness"}
    first = r._analyze("j", p)
    assert first["vars"]["loudness"] == -20.0 and r._analyze("j", p) == first and len(ran) == 1
    assert r._known_r128({"streams": STEREO}, "main")["integrated"] == -20.0                   # reprise par « Correction de sonie »
    media._CURRENT.clip = [1.0, 2.0]
    try:
        assert r._known_r128({"streams": STEREO}, "main") is None
    finally:
        media._CURRENT.clip = None


def test_proxy_shares_the_loudness_of_a_stereo_source(tmp_path):
    """Relevée par une sortie à part : les arguments du proxy lui-même ne changent pas."""
    from types import SimpleNamespace as N

    from mam.transcoder.ffmpeg import Profile, proxy_args
    from mam.transcoder.worker import Transcoder
    a, b = proxy_args("/w/s", "/w/p", Profile()), proxy_args("/w/s", "/w/p", Profile(), loudness="/w/r128.txt")
    i = b.index("null") + 2
    assert b[:2] + b[i:] == a and "ebur128=peak=true" in b[b.index("-af") + 1]
    c = cache(tmp_path)
    (tmp_path / "r128.txt").write_text("lavfi.r128.I=-23.0\nlavfi.r128.true_peak=0.5\n")
    streams = list(STEREO)
    t = N(_job=N(peaks=(str(tmp_path / "peaks.txt"), 0.1), source=("k", "v"), clip=None, loudness=None), source_cache=c, timeout=1,
          probe=lambda *x: {"streams": streams})
    Transcoder._peaks_for(t, "s")
    Transcoder._share_loudness(t)
    assert c.measure("k", "v", "stereo")["integrated"] == -23.0
    for change in ({"clip": (0, 1)}, {"source": None}):
        t._job = N(**{**vars(t._job), "loudness": None, "source": ("k", "v"), "clip": None, **change})
        Transcoder._peaks_for(t, "s")
        assert t._job.loudness is None
