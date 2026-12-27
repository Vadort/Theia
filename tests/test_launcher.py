"""Service ffmpeg-launcher : API étroite, conteneur restreint construit par le lanceur, nettoyage
systématique (succès, échec, délai, déconnexion, orphelins), capacité limitée, jeton obligatoire."""
import json
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from mam.launcher import main as launcher_main
from mam.launcher.main import LABEL, JobIn, Launcher, Settings

TOKEN = "jeton-de-test-du-lanceur"


class FakeBackend:
    def __init__(self, ncpu=4, mem=8 * 1024 ** 3):
        self.ncpu, self.mem = ncpu, mem
        self.containers = {}      # id → dict
        self.specs, self.removed, self.killed = [], [], []
        self.exit_code, self.progress, self.block = 0, ["frame=1", "out_time_us=1000000", "out_time_us=2000000", "progress=end"], None

    def info(self):
        return self.ncpu, self.mem

    def jobs(self):
        return [{"id": cid, "job": c["job"], "state": c["state"], "created": c["created"]} for cid, c in self.containers.items()]

    def remove_labelled(self, label):
        self.cleaned = label

    def run(self, name, spec):
        cid = uuid.uuid4().hex
        self.specs.append(spec)
        self.containers[cid] = {"job": spec["labels"].get(LABEL), "state": "running", "created": time.time()}
        return cid

    def stdout_lines(self, cid):
        yield from self.progress
        if self.block is not None:
            self.block.wait(5)                  # conteneur bloqué jusqu'à ce qu'on le tue

    def wait(self, cid):
        if cid in self.containers:
            self.containers[cid]["state"] = "exited"
        return 137 if cid in self.killed else self.exit_code

    def stderr_tail(self, cid):
        return "Invalid data found when processing input"

    def export(self, cid, path, limit):
        return b"filtres"

    def kill(self, cid):
        self.killed.append(cid)
        if self.block is not None:
            self.block.set()

    def remove(self, cid):
        self.removed.append(cid)
        self.containers.pop(cid, None)


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("LAUNCHER_TOKEN", TOKEN)
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "2")
    backend = FakeBackend()
    launcher = Launcher(backend, Settings())
    launcher_main.app.dependency_overrides[launcher_main.get_launcher] = lambda: launcher
    yield TestClient(launcher_main.app), backend, launcher
    launcher_main.app.dependency_overrides.clear()


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def job(job_id=None, args=None, timeout=30):
    jid = job_id or str(uuid.uuid4())
    return {"job_id": jid, "args": args or ["-i", f"/work/{jid}/source", f"/work/{jid}/proxy.mp4"], "timeout_s": timeout}


def events(response):
    return [json.loads(line) for line in response.text.splitlines() if line]


# --- Sécurité de l'API -------------------------------------------------------------------------

def test_token_required_and_fail_closed(setup, monkeypatch):
    client, *_ = setup
    assert client.get("/health").status_code == 200
    assert client.post("/jobs", json=job()).status_code == 401
    assert client.post("/jobs", json=job(), headers={"Authorization": "Bearer faux"}).status_code == 401
    monkeypatch.setenv("LAUNCHER_TOKEN", "")
    assert client.get("/capacity", headers={"Authorization": "Bearer "}).status_code == 401   # pas de jeton configuré


@pytest.mark.parametrize("bad_args", [
    lambda j: ["-i", "/etc/passwd", f"/work/{j}/out.mp4"],                 # chemin hors du job
    lambda j: ["-i", f"/work/{uuid.uuid4()}/source", f"/work/{j}/o.mp4"],  # dossier d'un autre job
    lambda j: ["-i", f"/work/{j}/../x/source", f"/work/{j}/o.mp4"],        # remontée
    lambda j: ["-i", "a\x00b"],
    lambda j: ["x"] * 257,                                                 # trop d'arguments (256 au plus)
])
def test_invalid_arguments_refused(setup, bad_args):
    client, backend, _ = setup
    jid = str(uuid.uuid4())
    assert client.post("/jobs", json=job(jid, bad_args(jid)), headers=AUTH).status_code == 422
    assert backend.specs == []                                             # aucun conteneur créé


def test_container_spec_is_restricted(setup):
    """La spécification est construite par le lanceur : l'appelant ne choisit ni image, ni montage, ni privilège."""
    client, backend, _ = setup
    jid = str(uuid.uuid4())
    assert client.post("/jobs", json=job(jid), headers=AUTH).status_code == 200
    spec = backend.specs[0]
    hc = spec["host_config"]
    assert spec["entrypoint"] == ["ffmpeg"] and spec["user"] == "10001:10001" and spec["image"] == "mam-transcoder:latest"
    assert hc["network_mode"] == "none" and hc["read_only"] is True and hc["privileged"] is False
    assert hc["cap_drop"] == ["ALL"] and "no-new-privileges:true" in hc["security_opt"]
    assert hc["mem_limit"] == hc["memswap_limit"] == 768 * 1024 ** 2 and hc["nano_cpus"] == 2_000_000_000 and hc["cpu_shares"] == 512 and hc["pids_limit"] == 128
    assert hc["mounts"] == [{"Type": "volume", "Source": "mam-ffmpeg-work", "Target": f"/work/{jid}", "ReadOnly": False,
                             "VolumeOptions": {"Subpath": jid}}]            # seul montage : le dossier du job
    assert "binds" not in hc and "devices" not in hc
    assert spec["command"][:8] == ["-nostdin", "-hide_banner", "-v", "error", "-y", "-progress", "pipe:1", "-nostats"]


# --- Exécution et nettoyage --------------------------------------------------------------------

def test_success_streams_progress_and_removes_container(setup):
    client, backend, launcher = setup
    ev = events(client.post("/jobs", json=job(), headers=AUTH))
    assert [e["event"] for e in ev] == ["started", "progress", "progress", "done"]
    assert ev[1]["out_time_us"] == 1_000_000 and ev[-1] == {"event": "done", "exit_code": 0, "timed_out": False, "timeout_reason": None, "error": None}
    assert backend.containers == {} and len(backend.removed) == 1 and launcher.active == {}


def test_failure_reports_ffmpeg_error_and_removes_container(setup):
    client, backend, _ = setup
    backend.exit_code = 1
    done = events(client.post("/jobs", json=job(), headers=AUTH))[-1]
    assert done["exit_code"] == 1 and "Invalid data" in done["error"] and not done["timed_out"]
    assert backend.containers == {}


def test_timeout_kills_and_removes_container(setup):
    client, backend, _ = setup
    backend.block = threading.Event()
    done = events(client.post("/jobs", json=job(timeout=1), headers=AUTH))[-1]
    assert done["timed_out"] is True and backend.killed and backend.containers == {}


def test_container_removed_when_client_disconnects(setup):
    _, backend, launcher = setup
    jid = str(uuid.uuid4())
    j = JobIn(**job(jid))
    gen = launcher.stream(j, launcher.start(j))
    next(gen)                                   # « started » reçu, puis l'appelant disparaît
    gen.close()
    assert backend.containers == {} and launcher.active == {}


def test_capacity_limit_enforced(setup):
    client, backend, launcher = setup
    for _ in range(2):
        backend.containers[uuid.uuid4().hex] = {"job": str(uuid.uuid4()), "state": "running", "created": time.time()}
    r = client.post("/jobs", json=job(), headers=AUTH)
    assert r.status_code == 429 and len(backend.specs) == 0
    cap = client.get("/capacity", headers=AUTH).json()
    assert cap["effective_limit"] == 2 and cap["absolute_max"] == 24 and cap["running"] == 2


def test_configured_limit_above_24_is_capped(monkeypatch):
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "50")
    assert Launcher(FakeBackend(ncpu=64, mem=256 * 1024 ** 3), Settings()).limit == 24


def test_limit_reduced_on_small_server(monkeypatch):
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "8")
    monkeypatch.setenv("FFMPEG_CONTAINER_MEMORY", "1g")
    assert Launcher(FakeBackend(ncpu=16, mem=4 * 1024 ** 3), Settings()).limit == 3   # 80 % de 4 Go / 1 Go


def test_orphans_reaped_at_startup_and_periodically(setup):
    _, backend, launcher = setup
    old = uuid.uuid4().hex
    backend.containers[old] = {"job": str(uuid.uuid4()), "state": "exited", "created": time.time() - 10_000}
    assert launcher.reap() == 1 and old not in backend.containers
    backend.containers["x"] = {"job": "j", "state": "running", "created": time.time()}
    assert launcher.reap(startup=True) == 1 and backend.containers == {}


def test_gpu_test_container_is_never_reaped_during_the_check(setup):
    """Essai NVENC/OpenCL en cours pendant un nettoyage (périodique ou au démarrage) : son conteneur est suivi, donc
    jamais supprimé comme orphelin ; avant, la lecture de ses journaux échouait (409) en pleine vérification."""
    _, backend, launcher = setup
    reaped = []
    real_wait = backend.wait

    def wait_with_reap(cid):
        reaped.append(launcher.reap() + launcher.reap(startup=True))      # nettoyages pendant l'essai
        return real_wait(cid)
    backend.wait = wait_with_reap
    st = launcher.nvenc_status()
    assert reaped == [0, 0] and st["available"] is True                  # essai NVENC, puis préparation des filtres CUDA
    assert backend.containers == {} and launcher.active == {}             # supprimé à la fin, plus suivi


def test_slow_docker_is_not_a_missing_gpu(monkeypatch):
    """Docker trop lent pour démarrer l'essai (serveur très chargé) : la carte reconnue juste avant reste utilisée."""
    from mam.launcher.main import Launcher
    lau = Launcher.__new__(Launcher)
    lau.s = type("S", (), {f"{a}_{k}": v for a in ("nvenc", "opencl", "cuda") for k, v in (("mode", "auto"), ("check_seconds", 300))})()
    lau.lock, lau.active, lau.limit = threading.RLock(), {}, 4
    lau._spec = lambda job, cmd: {"host_config": {}}
    lau._with_gpu = lambda spec: spec
    lau._cpu_running = lambda running: 0

    class Slow:
        error = "UnixHTTPConnectionPool(host='localhost', port=None): Read timed out. (read timeout=30)"

        def jobs(self):
            return []

        def run(self, name, spec):
            raise RuntimeError(self.error)
    lau.backend = Slow()
    lau._gpu = {}
    assert lau.gpu_status("nvenc")["conclusive"] is False and lau._gpu == {}         # rien de connu : à refaire bientôt
    lau._gpu = {"nvenc": {"available": True, "reason": "ok", "checked_at": 0}}
    assert lau.gpu_status("nvenc") == {"available": True, "reason": "ok"}
    Slow.error = 'could not select device driver "nvidia" with capabilities: [[gpu]]'
    assert lau.gpu_status("nvenc")["available"] is False and lau._gpu["nvenc"]["available"] is False


def test_gpu_check_interrupted_is_reported_not_raised(setup):
    _, backend, launcher = setup

    def gone(cid):
        raise RuntimeError("conteneur disparu")
    backend.wait = gone
    st = launcher.nvenc_status()
    assert st["available"] is False and "essai interrompu" in st["reason"] and launcher.active == {}
    backend.wait = lambda cid: 0
    assert launcher.nvenc_status()["available"] is True                   # non mis en cache : nouvel essai


def test_delete_job_stops_container(setup):
    client, backend, _ = setup
    jid = str(uuid.uuid4())
    backend.containers["c1"] = {"job": jid, "state": "running", "created": time.time()}
    assert client.delete(f"/jobs/{jid}", headers=AUTH).status_code == 204 and "c1" in backend.removed
    assert client.delete(f"/jobs/{uuid.uuid4()}", headers=AUTH).status_code == 404


# --- Envoi PAD : outils MXF et dossier temporaire du stockage de playout ------------------------

def pad_job(tool="raw2bmx", path=None, args=None):
    jid, sid, send = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    path = path if path is not None else f"Antenne/.theia-send-{send}"
    return {"job_id": jid, "tool": tool, "timeout_s": 60, "output_dir": {"storage_id": sid, "path": path},
            "args": args or ["-o", "/output/pad.mxf", "--wave", "/output/a1.wav"]}, sid, path


def test_pad_job_mounts_only_the_send_temp_dir(setup, monkeypatch):
    client, backend, launcher = setup
    launcher.s.storage_host_root = "/srv/mam/storages"
    body, sid, path = pad_job()
    assert client.post("/jobs", json=body, headers=AUTH).status_code == 200
    spec = backend.specs[0]
    assert spec["entrypoint"] == ["raw2bmx"] and spec["command"] == body["args"]           # outil de la liste fermée
    out = [m for m in spec["host_config"]["mounts"] if m["Target"] == "/output"]
    assert out == [{"Type": "bind", "Source": f"/srv/mam/storages/{sid}/{path}", "Target": "/output", "ReadOnly": False,
                    "BindOptions": {"Propagation": "rslave"}}]
    assert spec["host_config"]["network_mode"] == "none" and spec["host_config"]["read_only"] is True


def test_storage_host_root_read_from_own_mount(setup):
    client, backend, launcher = setup
    launcher.s.storage_host_root = ""
    backend.host_path = lambda target: "/home/mxl/mam/storages" if target == "/storages" else None
    body, sid, path = pad_job(tool="mxf2raw", args=["--info", "/output/pad.mxf"])
    assert client.post("/jobs", json=body, headers=AUTH).status_code == 200
    assert backend.specs[0]["host_config"]["mounts"][-1]["Source"] == f"/home/mxl/mam/storages/{sid}/{path}"
    backend.host_path = lambda target: None                                   # montage absent : refus explicite
    body, *_ = pad_job()
    assert client.post("/jobs", json=body, headers=AUTH).status_code == 409


@pytest.mark.parametrize("path, tool, args", [
    ("Antenne", "raw2bmx", None),                                              # pas un dossier d'envoi
    (f"../x/.theia-send-{uuid.uuid4()}", "raw2bmx", None),                     # remontée
    (f".cache/.theia-send-{uuid.uuid4()}", "raw2bmx", None),                   # dossier caché intermédiaire
    (f".theia-send-{uuid.uuid4()}/../..", "raw2bmx", None),
    (None, "bash", None),                                                      # outil hors liste
    (None, "raw2bmx", ["-o", "/etc/passwd"]),                                  # chemin hors des montages
    (None, "mxf2raw", ["--info", "/output/../../secret"]),
])
def test_pad_job_refused_outside_rules(setup, path, tool, args):
    client, backend, launcher = setup
    launcher.s.storage_host_root = "/srv/mam/storages"
    body, *_ = pad_job(tool=tool, path=path, args=args)
    assert client.post("/jobs", json=body, headers=AUTH).status_code == 422
    assert backend.specs == []


def test_finished_job_is_not_reaped_while_being_removed(setup):
    """Fin de job et nettoyage périodique simultanés : le conteneur reste suivi jusqu'à sa suppression, le nettoyage
    ne le prend jamais pour un orphelin (constaté : 404 / 409 « removal already in progress » en avertissement)."""
    client, backend, launcher = setup
    seen = []
    real_remove = backend.remove

    def remove_with_reap(cid):
        seen.append(launcher.reap())                                       # nettoyage pendant la suppression
        real_remove(cid)
    backend.remove = remove_with_reap
    r = client.post("/jobs", json=job(), headers=AUTH)
    assert r.status_code == 200 and '"exit_code": 0' in r.text
    assert seen == [0] and backend.containers == {} and launcher.active == {}


def test_docker_remove_tolerates_container_already_gone_or_being_removed():
    import docker.errors
    calls = []

    class Api:
        def __init__(self, exc):
            self.exc = exc

        def remove_container(self, cid, force):
            calls.append(cid)
            if self.exc:
                raise self.exc

    def resp(code):
        return type("R", (), {"status_code": code, "reason": "", "url": "u"})()
    backend = launcher_main.DockerBackend.__new__(launcher_main.DockerBackend)
    for exc in (None, docker.errors.NotFound("x", response=resp(404), explanation="No such container: x"),
                docker.errors.APIError("x", response=resp(409),
                                       explanation="removal of container x is already in progress")):
        backend.api = Api(exc)
        backend.remove("x")                                                # aucune exception
    backend.api = Api(docker.errors.APIError("boom", response=resp(500)))
    with pytest.raises(docker.errors.APIError):
        backend.remove("x")
    assert len(calls) == 4


def test_script_tool_only_runs_the_wrapper_without_network(setup):
    """Brique « Script » : python3 avec la seule enveloppe du dossier du job ; mêmes restrictions que FFmpeg."""
    client, backend, launcher = setup
    jid = str(uuid.uuid4())
    ok = {"job_id": jid, "args": ["-I", "-B", f"{launcher.s.work_root}/{jid}/wrapper.py"], "timeout_s": 30, "tool": "python3"}
    for bad in (["-c", "import os"], ["-I", "-B", f"{launcher.s.work_root}/{uuid.uuid4()}/wrapper.py"],
                ["-I", "-B", f"{launcher.s.work_root}/{jid}/script.py"]):
        assert client.post("/jobs", json={**ok, "job_id": jid, "args": bad}, headers=AUTH).status_code == 422
    assert client.post("/jobs", json={**ok, "gpu": True}, headers=AUTH).status_code == 422
    assert backend.specs == []
    assert client.post("/jobs", json=ok, headers=AUTH).status_code == 200
    spec = backend.specs[-1]
    assert spec["entrypoint"] == ["python3"] and spec["command"] == ok["args"]
    hc = spec["host_config"]
    assert hc["network_mode"] == "none" and hc["read_only"] and hc["cap_drop"] == ["ALL"]
    assert [m["Target"] for m in hc["mounts"]] == [f"{launcher.s.work_root}/{jid}"]


# --- Places GPU (jobs NVENC) ------------------------------------------------------------------------------------------

def _gpu_launcher(monkeypatch, cpu="2", gpu="2", mem=8 * 1024 ** 3):
    monkeypatch.setenv("LAUNCHER_TOKEN", TOKEN)
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", cpu)
    monkeypatch.setenv("FFMPEG_MAX_GPU_CONTAINERS", gpu)
    monkeypatch.setenv("FFMPEG_CONTAINER_MEMORY", "768m")
    backend = FakeBackend(ncpu=8, mem=mem)
    launcher = Launcher(backend, Settings())
    launcher._gpu["nvenc"] = {"available": True, "reason": "essai", "checked_at": time.time()}
    return backend, launcher


def _nvenc_job():
    j = JobIn(**job())
    return j.model_copy(update={"gpu": True, "gpu_api": "nvenc"})


def test_nvenc_jobs_use_their_own_places_and_never_block_cpu_jobs(monkeypatch):
    """CPU plein : un job NVENC démarre quand même sur une place GPU ; places GPU pleines : 429, les places CPU restent
    aux jobs CPU ; une place libérée est rendue au bon budget."""
    backend, launcher = _gpu_launcher(monkeypatch)
    assert launcher.limit == 2 and launcher.gpu_limit == 2
    cpu = [launcher.start(JobIn(**job())) for _ in range(2)]
    with pytest.raises(launcher_main.HTTPException) as busy:
        launcher.start(JobIn(**job()))
    assert busy.value.status_code == 429
    g1, g2 = _nvenc_job(), _nvenc_job()
    launcher.start(g1)
    launcher.start(g2)                                                      # CPU plein : GPU quand même
    with pytest.raises(launcher_main.HTTPException) as gbusy:
        launcher.start(_nvenc_job())
    assert gbusy.value.status_code == 429 and "GPU" in gbusy.value.detail
    launcher.cleanup(str(g1.job_id), launcher.active[str(g1.job_id)])
    with pytest.raises(launcher_main.HTTPException):
        launcher.start(JobIn(**job()))                                      # place GPU libérée : pas une place CPU
    launcher.start(_nvenc_job())
    assert len(cpu) == 2 and len(launcher.gpu_jobs) == 2


def test_opencl_and_whisper_stay_on_cpu_places(monkeypatch):
    _, launcher = _gpu_launcher(monkeypatch)
    opencl = JobIn(**job()).model_copy(update={"gpu": True, "gpu_api": "opencl"})
    assert launcher.on_gpu_places(_nvenc_job()) and not launcher.on_gpu_places(opencl)


def test_gpu_places_bounded_and_off_without_nvenc(monkeypatch):
    _, launcher = _gpu_launcher(monkeypatch, cpu="4", gpu="20", mem=64 * 1024 ** 3)
    assert launcher.gpu_limit == 10                                         # maximum
    _, big = _gpu_launcher(monkeypatch, cpu="20", gpu="8", mem=64 * 1024 ** 3)
    assert (big.limit, big.gpu_limit) == (8, 8)                             # 8 processeurs, 1 par conteneur
    _, small = _gpu_launcher(monkeypatch, cpu="4", gpu="4", mem=4 * 1024 ** 3)
    assert small.gpu_limit == 0                                             # mémoire : 80 % déjà réservés aux places CPU
    _, twelve = _gpu_launcher(monkeypatch, cpu="4", gpu="6", mem=11939 * 1024 ** 2)     # 12 Go, 768 Mo par conteneur
    assert twelve.gpu_limit == 6
    monkeypatch.setenv("FFMPEG_NVENC", "off")
    _, off = _gpu_launcher(monkeypatch)
    assert off.gpu_limit == 0 and not off.on_gpu_places(_nvenc_job())       # NVENC désactivé : places CPU comme avant


def test_capacity_reports_gpu_places(monkeypatch):
    backend, launcher = _gpu_launcher(monkeypatch)
    launcher_main.app.dependency_overrides[launcher_main.get_launcher] = lambda: launcher
    try:
        launcher.start(_nvenc_job())
        cap = TestClient(launcher_main.app).get("/capacity", headers=AUTH).json()
    finally:
        launcher_main.app.dependency_overrides.clear()
    assert cap["effective_limit"] == 2 and cap["gpu_limit"] == 2 and cap["gpu_running"] == 1 and cap["gpu_configured"] == 2


def test_stuck_lock_fails_fast_and_marks_the_launcher_unhealthy(setup, monkeypatch):
    """Test de charge (2 h) : un appel Docker resté sans réponse a gardé le verrou 36 min ; les requêtes suivantes
    attendaient sans fin, jusqu'à priver /health de fil. Désormais : 503 au bout de l'attente bornée (le transcoder
    réessaie sans consommer ses tentatives) et santé en échec dès que le verrou est tenu trop longtemps."""
    client, backend, launcher = setup
    monkeypatch.setattr(launcher_main, "_live_launcher", lambda: launcher)
    launcher.lock.wait = 0.05
    assert client.get("/health").status_code == 200
    launcher.lock._lock.acquire()                      # un autre fil garde le verrou (appel Docker bloqué)
    launcher.lock.since = time.monotonic() - launcher_main.LOCK_STUCK_SECONDS - 1
    try:
        r = client.post("/jobs", headers=AUTH, json=job(str(uuid.uuid4())))
        assert r.status_code == 503 and "verrou" in r.json()["detail"]
        h = client.get("/health")
        assert h.status_code == 503 and h.json()["status"] == "stuck"
    finally:
        launcher.lock.since = None
        launcher.lock._lock.release()
    assert client.get("/health").status_code == 200
    assert backend.containers == {}                    # rien n'a été lancé pendant le blocage


def test_streams_use_their_own_docker_connection():
    """Flux suivis et attentes de fin : client Docker propre, fermé à la fin ; le pool des appels courts (sous le
    verrou, avec délai) ne reçoit jamais une connexion de flux abandonnée à mi-lecture."""
    backend = launcher_main.DockerBackend.__new__(launcher_main.DockerBackend)
    closed, shared = [], object()

    class OwnApi:
        def logs(self, *a, **kw):
            yield b"out_time_us=1\nout_time"
            yield b"_us=2\n"

        def wait(self, cid):
            return {"StatusCode": 0}

        def close(self):
            closed.append(True)
    backend.api = shared
    backend._own_client = lambda timeout: OwnApi()
    assert list(backend.stdout_lines("c")) == ["out_time_us=1", "out_time_us=2"]
    assert backend.wait("c") == 0 and closed == [True, True]
    gen = backend.stdout_lines("c")
    next(gen)
    gen.close()                                        # client parti en plein flux
    assert closed == [True, True, True]


# --- Tour d'attente (priorité, puis ordre d'arrivée) ----------------------------------------------------------------

def _ask(launcher, waiter, priority=0, waited=0.0, gpu=True, first=False):
    """Une demande : « ok » si elle démarre, sinon « suivant » (premier de la file) ou « attend »."""
    j = _nvenc_job() if gpu else JobIn(**job())
    j = j.model_copy(update={"waiter": waiter, "priority": priority, "waited_s": waited, "first": first})
    try:
        launcher.start(j)
        return "ok"
    except launcher_main.HTTPException as exc:
        assert exc.status_code == 429
        return "suivant" if (exc.headers or {}).get("X-Theia-Next") == "1" else "attend"


def _free_gpu(launcher):
    jid = next(iter(launcher.gpu_jobs))
    launcher.cleanup(jid, launcher.active[jid])


def test_places_are_given_by_priority_then_arrival(monkeypatch):
    """Constaté en test de charge : chaque proxy réessayait de son côté, un proxy récent doublait celui qui attendait
    depuis 4 minutes."""
    _, launcher = _gpu_launcher(monkeypatch)
    for _ in range(2):
        launcher.start(_nvenc_job())                                        # places GPU pleines
    old, young, urgent = (uuid.uuid4() for _ in range(3))
    assert _ask(launcher, old, waited=240) == "suivant"
    assert _ask(launcher, young) == "attend"
    _free_gpu(launcher)
    assert _ask(launcher, young) == "attend"                                # place libre, mais ce n'est pas son tour
    assert _ask(launcher, urgent, priority=3) == "ok"
    assert _ask(launcher, uuid.uuid4(), gpu=False) == "ok"                  # places CPU : autre file
    _free_gpu(launcher)
    assert _ask(launcher, young) == "attend"
    assert _ask(launcher, old, waited=250) == "ok"
    _free_gpu(launcher)
    assert _ask(launcher, young) == "ok" and launcher.waiting == {}


def test_proxies_go_before_workflow_bricks_with_a_bounded_head_start(monkeypatch):
    """À priorité égale, un proxy passe avant une brique plus ancienne, mais jamais avant une brique arrivée 30 min plus
    tôt, ni avant une priorité plus haute."""
    _, launcher = _gpu_launcher(monkeypatch)
    for _ in range(2):
        launcher.start(_nvenc_job())
    brick, forgotten, high, proxy = (uuid.uuid4() for _ in range(4))
    assert _ask(launcher, brick, waited=1200) == "suivant"
    assert _ask(launcher, proxy, first=True) == "suivant"
    assert _ask(launcher, brick, waited=1200) == "attend"
    assert _ask(launcher, forgotten, waited=1900) == "suivant"
    assert _ask(launcher, high, priority=2) == "suivant"
    for who, kw in ((high, {"priority": 2}), (forgotten, {}), (proxy, {"first": True}), (brick, {})):
        _free_gpu(launcher)
        assert _ask(launcher, who, **kw) == "ok"


def test_gpu_usage_read_by_one_small_container_outside_the_places(monkeypatch):
    """Un seul conteneur pour toutes les mesures, sans montage ni place occupée ; rien sans carte utilisable."""
    from mam.launcher import gpu_watch
    backend, launcher = _gpu_launcher(monkeypatch)
    backend.progress = ["0, NVIDIA GeForce GTX 1050 Ti, 12, 34, 5, 475, 4096, 44, [N/A]", "ligne illisible"]
    backend.block = threading.Event()
    launcher._gpu["nvenc"]["available"] = False
    assert launcher.gpu_usage() == [] and backend.specs == []
    launcher._gpu["nvenc"]["available"] = True
    launcher.gpu_usage()
    until = time.monotonic() + 3
    while not (rows := launcher.gpu_usage()) and time.monotonic() < until:
        time.sleep(0.01)
    assert rows == [{"index": "0", "name": "NVIDIA GeForce GTX 1050 Ti", "utilization": 12.0, "encoder": 34.0, "decoder": 5.0,
                     "memory_used": 475 * 1024 ** 2, "memory_total": 4096 * 1024 ** 2, "temperature": 44.0, "power": None}]
    [spec] = backend.specs
    host = spec["host_config"]
    assert LABEL not in spec["labels"] and backend.cleaned == gpu_watch.LABEL and launcher.active == {}
    assert spec["entrypoint"] == ["timeout"] and spec["command"][1] == "nvidia-smi"
    assert host["mounts"] == [] and host["network_mode"] == "none" and host["read_only"] and host["mem_limit"] == 128 * 1024 ** 2
    monkeypatch.setattr(gpu_watch, "STALE", -1)
    assert launcher.gpu_usage() == []                                       # mesure ancienne : jamais une valeur figée
    backend.block.set()
    launcher.watch._thread.join(3)
    assert len(backend.removed) == 1


def test_a_request_that_never_comes_back_loses_its_turn(monkeypatch):
    _, launcher = _gpu_launcher(monkeypatch)
    for _ in range(2):
        launcher.start(_nvenc_job())
    gone, other = uuid.uuid4(), uuid.uuid4()
    assert _ask(launcher, gone, priority=3) == "suivant"
    _free_gpu(launcher)
    assert _ask(launcher, other) == "attend"
    monkeypatch.setattr(launcher_main, "WAITER_TTL", -1.0)
    launcher._take_turn(_nvenc_job(), True)                                 # délai dépassé : tour perdu
    assert gone not in launcher.waiting
    monkeypatch.setattr(launcher_main, "WAITER_TTL", 10.0)
    assert _ask(launcher, other) == "ok"


# --- Filtres CUDA compilés une fois, copiés dans chaque job GPU -------------------------------------------------------

def test_cuda_filters_compiled_once_and_given_to_each_gpu_job(monkeypatch):
    backend, launcher = _gpu_launcher(monkeypatch)
    launcher._gpu.clear()
    assert launcher.gpu_status("nvenc")["available"]
    warm = backend.specs[-1]
    assert "yadif_cuda" in " ".join(warm["command"]) and warm["host_config"]["mounts"] == [] and launcher.cuda_seed == b"filtres"
    assert warm["host_config"]["cap_drop"] == ["ALL"] and warm["host_config"]["network_mode"] == "none"
    n = len(backend.specs)
    launcher.gpu_status("nvenc", refresh=True)
    assert len(backend.specs) == n + 1                                      # nouvel essai NVENC, pas de recompilation
    j = _nvenc_job()
    launcher.start(j)
    spec = backend.specs[-1]
    assert spec["seed"] == (f"/work/{j.job_id}", b"filtres")
    assert spec["environment"]["CUDA_CACHE_PATH"] == f"/work/{j.job_id}/.cuda" and spec["host_config"]["read_only"] is True
    launcher.start(JobIn(**job()))
    assert "seed" not in backend.specs[-1]                                  # job CPU : rien


def test_cuda_warm_failure_changes_nothing_and_stops_retrying(monkeypatch):
    backend, launcher = _gpu_launcher(monkeypatch)
    launcher._gpu.clear()
    monkeypatch.setattr(backend, "export", lambda *a: (_ for _ in ()).throw(RuntimeError("Docker")))
    for _ in range(5):
        assert launcher.gpu_status("nvenc", refresh=True)["available"]
    assert sum("yadif_cuda" in " ".join(s["command"]) for s in backend.specs) == launcher_main.WARM_TRIES
    launcher.start(_nvenc_job())
    assert "seed" not in backend.specs[-1] and launcher.cuda_seed is None
    assert not [c for c in backend.containers.values() if c["state"] == "exited"]      # conteneurs d'essai retirés


def test_job_started_while_docker_lists_its_containers_is_not_reaped(setup):
    """Conteneur démarré entre le relevé des jobs suivis et la liste de Docker : il était supprimé en plein travail."""
    _, backend, launcher = setup
    real = backend.jobs

    def jobs():
        backend.containers["neuf"] = {"job": "j", "state": "running", "created": time.time()}
        launcher.active["j"] = "neuf"
        return real()
    backend.jobs = jobs
    assert launcher.reap() == 0 and "neuf" in backend.containers


def test_cpu_burst_never_changes_the_number_of_places_nor_the_scripts(monkeypatch):
    monkeypatch.setenv("FFMPEG_CONTAINER_CPUS_BURST", "16")
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "4")
    launcher = Launcher(FakeBackend(), Settings())
    cpus = lambda **kw: launcher.spec(JobIn(job_id=uuid.uuid4(), args=["-version"], timeout_s=60, **kw), ["-version"])["host_config"]  # noqa: E731
    assert launcher.limit == 4 and cpus()["nano_cpus"] == launcher.host_cpus * 10 ** 9      # Docker refuse plus que le serveur
    assert cpus(tool="python3")["nano_cpus"] == 10 ** 9
    assert cpus(input_dir=uuid.uuid4())["cpu_shares"] > cpus()["cpu_shares"]               # le direct passe avant
    monkeypatch.setenv("FFMPEG_CONTAINER_CPUS_BURST", "1")
    assert Launcher(FakeBackend(), Settings()).s.cpus_burst == 1


def test_gpu_trial_container_is_not_an_orphan_while_it_is_removed(setup):
    """Essai terminé, oublié juste avant sa suppression : le nettoyage signalait un job interrompu qui n'existait pas."""
    _, backend, launcher = setup
    real, reaped = backend.remove, []

    def remove(cid):
        backend.remove = real
        reaped.append(launcher.reap())
        return real(cid)
    backend.remove = remove
    assert launcher.nvenc_status()["available"] is True and reaped == [0] and launcher.active == {}


def test_large_container_for_heavy_cpu_encodes_only(setup, monkeypatch):
    from mam.launcher.main import JobIn
    client, backend, launcher = setup
    j = job()
    launcher.start(JobIn(**j, size="large"))
    assert backend.specs[-1]["host_config"]["mem_limit"] == launcher.s.memory_large
    assert launcher.weight(JobIn(**job(), size="large")) == launcher.limit == 2       # petit serveur : toutes les places, pas jamais
    assert client.post("/jobs", json=job(), headers=AUTH).status_code == 429          # rien à côté
    for bad in ({"gpu": True}, {"tool": "raw2bmx"}):
        with pytest.raises(Exception) as e:
            launcher.validate(JobIn(**job(), size="large", **bad))
        assert e.value.status_code == 422


@pytest.mark.parametrize("code,silent", [(404, True), (409, True), (500, False)])
def test_error_log_of_a_container_just_removed_is_empty(code, silent):
    """Job annulé : son conteneur est supprimé pendant la lecture de son journal ; ce n'est pas une panne du lanceur."""
    from types import SimpleNamespace

    import docker.errors

    from mam.launcher.main import DockerBackend

    def logs(*_a, **_k):
        raise docker.errors.APIError("Conflict", response=SimpleNamespace(status_code=code, reason="x", url="u"))
    backend = DockerBackend.__new__(DockerBackend)
    backend.api = SimpleNamespace(logs=logs)
    if silent:
        assert backend.stderr_tail("c") == ""
    else:
        with pytest.raises(docker.errors.APIError):
            backend.stderr_tail("c")


def test_slow_docker_is_not_a_failure(setup):
    """Docker sans réponse à temps : 503 (le job attend et revient), jamais 500 (compté comme un échec du traitement)."""
    from requests.exceptions import ReadTimeout
    client, backend, launcher = setup
    real, backend.run = backend.run, lambda name, spec: (_ for _ in ()).throw(ReadTimeout("read timeout=30"))
    body = job()
    assert client.post("/jobs", headers=AUTH, json=body).status_code == 503
    backend.run = real
    assert launcher.active == {} and client.post("/jobs", headers=AUTH, json=body).status_code == 200     # rien de retenu
