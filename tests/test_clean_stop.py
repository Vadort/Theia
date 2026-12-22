"""Arrêt des services : le processus n° 1 d'un conteneur ignore SIGTERM s'il n'a pas de gestionnaire (Docker le tuait
alors au bout du délai de grâce, code 137) ; connexions inactives de l'API gardées plus longtemps que par Traefik."""
import asyncio
import os
import pathlib
import re
import signal
import threading

from mam import script_proxy
from mam.workflows import engine

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_script_proxy_stops_on_sigterm(monkeypatch):
    monkeypatch.setenv("SCRIPT_PROXY_PORT", "0")
    monkeypatch.setattr(script_proxy, "_key", lambda: b"k")
    monkeypatch.setattr("mam.logs.configure_logging", lambda *_: None)
    timer = threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM))
    real = asyncio.start_server

    async def start(handler, _host, port):
        server = await real(handler, "127.0.0.1", port)
        timer.start()
        return server
    monkeypatch.setattr(asyncio, "start_server", start)
    script_proxy.main()                                     # rend la main : sinon le test reste bloqué


def test_workflow_engine_finishes_its_step_on_sigterm(monkeypatch):
    done = []

    def run_forever(_session, stop, *_):
        os.kill(os.getpid(), signal.SIGTERM)
        stop.wait(10)
        done.append(stop.is_set())                          # étape en cours terminée avant la sortie
    monkeypatch.setattr(engine, "run_forever", run_forever)
    monkeypatch.setattr(engine, "run_search_trigger", lambda _s, stop, *_: stop.wait(10))
    monkeypatch.setattr(engine, "heartbeat", lambda stop, _n: stop.wait(10))
    monkeypatch.setattr("mam.metrics.start_metrics_server", lambda *_: None)
    monkeypatch.setattr("mam.logs.configure_logging", lambda *_: None)
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        engine.main()
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    assert done and all(done)
    grace = re.search(r"python -m mam\.workflows\.engine.*?stop_grace_period: (\d+)s",
                      (ROOT / "deploy/swarm/stack.yml").read_text(), re.S)
    assert engine.STOP_WAIT_SECONDS < int(grace[1])


def test_api_keeps_idle_connections_longer_than_traefik():
    for name in ("docker-compose.yml", "deploy/swarm/stack.yml"):
        [line] = [x for x in (ROOT / name).read_text().splitlines() if "exec uvicorn mam.api.main:app" in x]
        assert int(re.search(r"--timeout-keep-alive (\d+)", line)[1]) > 90      # idleConnTimeout de Traefik : 90 s
