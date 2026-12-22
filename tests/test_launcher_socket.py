"""Swarm à plusieurs nœuds FFmpeg : le transcoder joint le lanceur de SON nœud par un socket Unix (volume local au
nœud), jamais celui d'un autre nœud. Transport réel : uvicorn sur le socket, client urllib3 du transcoder."""
import json
import os
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

import mam.launcher.main as launcher_main
from mam.transcoder.remote import LauncherError, LauncherRunner


@pytest.fixture
def unix_launcher(tmp_path, monkeypatch):
    sock = str(tmp_path / "run" / "launcher.sock")
    monkeypatch.setenv("LAUNCHER_SOCKET", sock)
    seen = []
    app = FastAPI()

    @app.get("/capacity")
    def capacity():
        return {"effective_limit": 3, "configured": 8}

    @app.post("/jobs")
    def jobs(body: dict):
        seen.append(body)

        def stream():
            yield json.dumps({"event": "progress", "out_time_us": 5_000_000}) + "\n"
            yield json.dumps({"event": "done", "exit_code": 0}) + "\n"
        return StreamingResponse(stream(), media_type="application/x-ndjson")
    monkeypatch.setattr(launcher_main, "app", app)
    threading.Thread(target=launcher_main.serve, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True).start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            LauncherRunner("unix://" + sock, "t", str(tmp_path)).capacity()
            break
        except Exception:
            time.sleep(0.05)
    return sock, seen, tmp_path


def test_transcoder_reaches_its_node_launcher_over_unix_socket(unix_launcher):
    sock, seen, work = unix_launcher
    assert oct(os.stat(sock).st_mode & 0o777) == "0o660"               # même utilisateur que le transcoder
    runner = LauncherRunner("unix://" + sock, "t", str(work))
    assert runner.capacity()["effective_limit"] == 3
    progress = []
    with runner.workspace():
        runner(["-i", "in.mp4", "out.mp4"], 30, on_progress=progress.append, duration=10)
    assert seen[0]["args"] == ["-i", "in.mp4", "out.mp4"] and progress == [0.5]   # avancement lu en flux


def test_missing_socket_is_a_transient_launcher_error(tmp_path):
    runner = LauncherRunner(f"unix://{tmp_path}/absent.sock", "t", str(tmp_path))
    with pytest.raises(Exception):
        runner.capacity()
    with runner.workspace(), pytest.raises(LauncherError, match="lanceur injoignable"):
        runner(["-version"], 5)
    # Lanceur en redémarrage (socket absent, connexion refusée) : « attendre », pas un échec du traitement.
    from mam.transcoder.remote import LauncherBusy, LauncherUnavailable
    with runner.workspace(), pytest.raises(LauncherUnavailable) as info:
        runner(["-version"], 5)
    assert isinstance(info.value, LauncherBusy)


def test_stale_socket_replaced_at_restart(tmp_path, monkeypatch):
    """Arrêt brutal : le fichier du socket reste ; le lanceur suivant le remplace au lieu d'échouer."""
    import socket
    sock = tmp_path / "launcher.sock"
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(sock))
    s.close()
    monkeypatch.setenv("LAUNCHER_SOCKET", str(sock))
    app = FastAPI()
    app.get("/capacity")(lambda: {"effective_limit": 1})
    monkeypatch.setattr(launcher_main, "app", app)
    threading.Thread(target=launcher_main.serve, kwargs={"host": "127.0.0.1", "port": 0}, daemon=True).start()
    deadline = time.monotonic() + 10
    while True:
        try:
            assert LauncherRunner(f"unix://{sock}", "t", str(tmp_path)).capacity() == {"effective_limit": 1}
            break
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def test_gpu_checks_wait_for_the_launcher_trial_not_5_seconds(tmp_path):
    """Essai NVENC / OpenCL du lanceur (conteneur d'essai + analyse) : plus de 5 s. urllib3.Timeout(5, 120) voulait dire
    « 5 s au total » : la vérification échouait toujours (« Read timed out ») et l'analyse R 103 passait sur CPU."""
    import json as _json
    seen = []

    class Http:
        def request(self, method, url, headers=None, timeout=None, **kw):
            seen.append((url.rsplit("/", 1)[-1], timeout))
            return type("R", (), {"status": 200, "data": _json.dumps({"available": True, "reason": "ok", "effective_limit": 1}).encode()})()
    runner = LauncherRunner("http://launcher:9000", "t", str(tmp_path), http=Http())
    assert runner.opencl_status().available and runner.nvenc_status().available
    runner.capacity()
    for name, t in seen:
        assert t.total is None and t.connect_timeout == 5, name
    assert {n: t.read_timeout for n, t in seen} == {"opencl": 180, "nvenc": 180, "capacity": 10}



def test_full_launcher_answer_is_read_before_its_connection_goes_back_to_the_pool(tmp_path):
    """Lanceur plein (429) : la réponse est lue avant de rendre la connexion au pool. Sinon la requête suivante sur la
    même connexion échouait (« ResponseNotReady('Request-sent') » : corps de la 429 resté dans le tampon de lecture),
    16 transcriptions en échec au test de charge. Flux interrompu : connexion fermée, jamais réutilisée."""
    import urllib3
    from mam.transcoder.remote import LauncherBusy
    events = []

    class Resp:
        def __init__(self, status, lines=()):
            self.status, self.lines = status, lines

        def drain_conn(self):
            events.append("drain")

        def close(self):
            events.append("close")

        def release_conn(self):
            events.append("release")

        def __iter__(self):
            for line in self.lines:
                if line is None:
                    raise urllib3.exceptions.ProtocolError("connexion coupée")
                yield line

    answers = [Resp(429), Resp(200, [b'{"event": "progress", "out_time_us": 1}', None])]

    class Http:
        def request(self, method, url, **kw):
            events.append(method)
            return answers.pop(0) if method == "POST" else Resp(200)
    runner = LauncherRunner("http://launcher:9000", "t", str(tmp_path), http=Http())
    payload = {"job_id": "j", "args": ["-I", "-B", "w.py"], "timeout_s": 30, "tool": "python3"}
    with pytest.raises(LauncherBusy):
        runner._post("j", payload, 30, None, None, None)
    assert events == ["POST", "drain", "release"]
    events.clear()
    with pytest.raises(LauncherError):
        runner._post("j", payload, 30, None, None, None)
    assert events == ["POST", "DELETE", "close", "release"]
