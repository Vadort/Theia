"""Jobs FFmpeg en conteneurs dédiés, de bout en bout côté worker :
- worker → lanceur par HTTP réel (Docker simulé) : avancement, erreurs, délai, dossier du job nettoyé ;
- transcoder avec limite globale : jamais plus de conteneurs que de places, jobs excédentaires en file."""
import os
import socket
import threading
import time

import fakeredis
import pytest
import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from mam.db import Base
from mam.ffmpeg_slots import SlotPool
from mam.launcher import main as launcher_main
from mam.launcher.main import Launcher, Settings
from mam.models import Asset, Derivative, DerivativeKind, DerivativeStatus
from mam.queue import TaskQueue
from mam.runner import run_workers
from mam.transcoder.ffmpeg import FFmpegError, FFmpegTimeout, Profile
from mam.transcoder.remote import LauncherError, LauncherRunner
from mam.transcoder.worker import Transcoder
from test_launcher import TOKEN, FakeBackend
from web_mp4 import WEB_MP4, web_probe


class WritingBackend(FakeBackend):
    """Simule FFmpeg : écrit la sortie (dernier argument) dans le dossier du job, comme le ferait le conteneur."""

    def run(self, name, spec):
        self.last_output = spec["command"][-1]
        return super().run(name, spec)

    def stdout_lines(self, cid):
        if self.exit_code == 0 and self.block is None:
            with open(self.last_output, "wb") as f:
                f.write(b"x" * 100)
        yield from super().stdout_lines(cid)


@pytest.fixture
def launcher_server(tmp_path, monkeypatch):
    monkeypatch.setenv("LAUNCHER_TOKEN", TOKEN)
    monkeypatch.setenv("FFMPEG_WORK_ROOT", str(tmp_path))
    backend = WritingBackend()
    launcher = Launcher(backend, Settings())
    launcher_main.app.dependency_overrides[launcher_main.get_launcher] = lambda: launcher
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(launcher_main.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", backend, tmp_path
    server.should_exit = True
    thread.join(5)
    launcher_main.app.dependency_overrides.clear()


def run_job(runner, **kw):
    with runner.workspace() as work:
        runner(["-i", os.path.join(work, "source"), os.path.join(work, "proxy.mp4")], 5, **kw)
        return work, os.path.exists(os.path.join(work, "proxy.mp4"))


def test_worker_runs_job_through_launcher(launcher_server):
    url, backend, root = launcher_server
    runner = LauncherRunner(url, TOKEN, str(root))
    fractions = []
    work, produced = run_job(runner, on_progress=fractions.append, duration=4.0)
    assert produced and fractions == [0.25, 0.5]                 # avancement relayé (out_time_us / durée)
    assert not os.path.exists(work)                              # dossier du job supprimé
    assert backend.containers == {} and len(backend.removed) == 1  # conteneur supprimé
    assert runner.capacity()["effective_limit"] == 2


def test_worker_maps_errors(launcher_server):
    url, backend, root = launcher_server
    runner = LauncherRunner(url, TOKEN, str(root))
    backend.exit_code = 1
    with pytest.raises(FFmpegError, match="Invalid data"):
        run_job(runner)
    backend.exit_code, backend.block = 0, threading.Event()
    with runner.workspace() as work:
        with pytest.raises(FFmpegTimeout):
            runner(["-i", f"{work}/source", f"{work}/o.mp4"], 1)
    assert backend.containers == {} and not os.listdir(root)     # rien ne reste, ni conteneur ni dossier


def test_worker_with_wrong_token_or_unreachable_launcher(launcher_server, tmp_path):
    url, _, root = launcher_server
    with pytest.raises(LauncherError, match="401"):
        run_job(LauncherRunner(url, "faux", str(root)))
    with pytest.raises(LauncherError):
        run_job(LauncherRunner("http://127.0.0.1:9", TOKEN, str(root)))


def test_runner_requires_workspace(launcher_server):
    url, _, root = launcher_server
    with pytest.raises(RuntimeError):
        LauncherRunner(url, TOKEN, str(root))(["-i", "x", "y"], 5)


# --- Limite globale dans le transcoder ----------------------------------------------------------

def test_transcoder_respects_global_limit_and_queues_extra_jobs(tmp_path):
    # Base SQLite sur fichier, une connexion par fil : avec une connexion unique partagée par 5 fils
    # (StaticPool), des écritures concurrentes pouvaient se perdre et rendre le test instable.
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}", connect_args={"check_same_thread": False, "timeout": 30})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    queue = TaskQueue(fakeredis.FakeRedis(decode_responses=True), 2, 60, 3600)
    pool = SlotPool(queue.r, 2)
    lock, current, peak, waiting_seen = threading.Lock(), [0], [0], []

    class Storage:
        objects = {}

        def download(self, key, f):
            f.write(b"src")

        def put(self, key, f, ct):
            self.objects[key] = f.read()

    def ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None):
        with lock:
            current[0] += 1
            peak[0] = max(peak[0], current[0])
            waiting_seen.append(queue.stats("derive")["pending"])
        time.sleep(0.15)
        with open(args[-1], "wb") as f:
            f.write(WEB_MP4)
        with lock:
            current[0] -= 1

    ids = []
    with Session() as s:
        for i in range(6):
            a = Asset(title=f"v{i}", filename="v.mp4", mime_type="video/mp4", size_bytes=1, storage_key=f"o/{i}",
                      duration_seconds=2.0, media_metadata={"detected_kind": "video"})
            s.add(a)
            s.flush()
            ids.append(str(a.id))
        s.commit()
    for asset_id in ids:
        queue.enqueue("derive", "proxy", asset_id)
    t = Transcoder(Session, Storage(), queue, Profile(), timeout=5, ffmpeg=ffmpeg,
                   probe=web_probe)
    stop = threading.Event()
    worker = threading.Thread(target=run_workers, args=(queue, "derive", t.handle), kwargs={"concurrency": 5, "stop": stop, "slots": pool})
    import signal
    original = signal.signal
    signal.signal = lambda *a, **k: None          # run_workers installe des gestionnaires (fil principal seulement)
    try:
        worker.start()
        for _ in range(200):
            with Session() as s:
                if s.query(Derivative).filter(Derivative.kind == DerivativeKind.PROXY, Derivative.status == DerivativeStatus.READY).count() == 6:
                    break
            time.sleep(0.05)
    finally:
        stop.set()
        worker.join(10)
        signal.signal = original
    with Session() as s:
        assert s.query(Derivative).filter(Derivative.kind == DerivativeKind.PROXY, Derivative.status == DerivativeStatus.READY).count() == 6
    assert peak[0] == 2                             # 5 fils, mais jamais plus de 2 jobs simultanés
    assert max(waiting_seen) >= 1                   # des jobs attendaient leur tour dans la file
    assert pool.active() == 0                       # toutes les places rendues


def test_work_folders_left_by_a_crash_are_removed(tmp_path):
    """Coupure du serveur pendant un job : son dossier est supprimé plus tard, jamais celui d'un job en cours."""
    import os
    import time
    import uuid
    from mam.transcoder.remote import LauncherRunner, sweep_workspaces
    old = time.time() - 7 * 3600

    def folder(name, when, inner=None):
        d = tmp_path / name
        (d / "analyse0").mkdir(parents=True)
        (d / "analyse0" / "f").write_text("x")
        for p in (d / "analyse0" / "f", d / "analyse0", d):
            os.utime(p, (when, when))
        if inner:
            os.utime(d / "analyse0" / "f", (inner, inner))
        return d

    dead, recent = folder(str(uuid.uuid4()), old), folder(str(uuid.uuid4()), time.time())
    writing = folder(str(uuid.uuid4()), old, inner=time.time())          # fichier encore écrit
    others = [folder(".sources", old), folder("mam-dbbackup-x", old)]    # autres usages du volume
    runner = LauncherRunner("http://x", "t", str(tmp_path))
    with runner.workspace() as work:
        os.utime(work, (old, old))
        assert sweep_workspaces(str(tmp_path)) == 1
        assert not dead.exists() and os.path.isdir(work) and all(d.exists() for d in (recent, writing, *others))
    assert not os.path.exists(work) and sweep_workspaces(str(tmp_path / "absent")) == 0


def test_finished_job_is_kept_when_docker_holds_the_lock(tmp_path, monkeypatch):
    """Docker lent : un autre lancement garde le verrou plus longtemps que l'attente permise. Le job terminé est rendu
    normalement, et oublié : il peut être relancé."""
    monkeypatch.setenv("FFMPEG_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("LAUNCHER_TOKEN", TOKEN)
    launcher = Launcher(WritingBackend(), Settings())
    launcher.lock.wait = 0.05
    launcher.active["j"] = "c"
    launcher.gpu_jobs.add("j")
    held, free = threading.Event(), threading.Event()

    def slow():
        with launcher.lock:
            held.set()
            free.wait(5)
    t = threading.Thread(target=slow)
    t.start()
    held.wait(5)
    threading.Timer(0.3, free.set).start()
    launcher.cleanup("j", "c")
    t.join(5)
    assert launcher.active == {} and launcher.gpu_jobs == set()
