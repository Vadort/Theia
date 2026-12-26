"""Service d'enregistrement des ingests : réception → finalisation (stockage, asset, indexation),
reprise sans doublon, limites, espace disque, arrêt et redémarrage ; puis un vrai flux SRT (FFmpeg)."""
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid

import pytest
from sqlalchemy import select

from mam.config import get_settings
from mam.ingest.connectors import get_connector
from mam.ingest import recorder as recorder_mod
from mam.ingest.gate import PAT_WAIT_SECONDS, RecordingGate, is_pat
from mam.ingest.recorder import Process, Recorder, SourceWorker
from mam.models import Asset, IngestRecording, IngestSource
from mam.permissions import create_folder

SECRET = "phrase-secrete-srt-42"


def ts_chunk(packets=5):
    """Bloc MPEG-TS : un paquet PAT (point d'entrée d'un enregistrement) puis des paquets nuls."""
    pat = bytes([0x47, 0x40, 0x00, 0x10]) + b"\xff" * 184
    null = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\x00" * 184
    return pat + null * (packets - 1)


CHUNK = ts_chunk()          # 940 octets


class FakeProcess:
    """Simule FFmpeg. Écoute SRT (REC / STOP) : écrit le flux sur le tube `output_fd` — un premier bloc (connexion de
    l'émetteur), une pause `lead` (le temps que REC soit pris en compte), puis `chunks` blocs espacés de `gap`.
    Autres connecteurs : écrit le fichier de sortie et émet des blocs `-progress`."""

    def __init__(self, args, *, chunks=3, chunk=CHUNK, code=0, stderr=(), connect=True, hold=None, output_fd=None,
                 lead=0.3, gap=0.03):
        self.args, self.output = args, args[-1]
        self.chunks, self.chunk, self.code, self._stderr, self.connect, self.hold = chunks, chunk, code, stderr, connect, hold
        self.output_fd, self.lead, self.gap = output_fd, lead, gap
        self.terminated = threading.Event()

    def _stream(self):
        with os.fdopen(self.output_fd, "wb", buffering=0) as fh:
            if not self.connect:
                return
            fh.write(self.chunk)                     # connexion : signal présent
            self.terminated.wait(self.lead)
            for i in range(self.chunks):
                if self.terminated.is_set():
                    break
                fh.write(self.chunk)
                yield f"progress=continue {i}\n"
                self.terminated.wait(self.gap)
            if self.hold is not None:                 # émetteur toujours connecté jusqu'à l'arrêt
                self.terminated.wait(self.hold)
        yield "progress=end\n"

    def stdout_lines(self):
        if self.output_fd is not None:
            yield from self._stream()
            return
        if not self.connect:
            return
        size = 0
        with open(self.output, "wb") as fh:
            for i in range(self.chunks):
                if self.terminated.is_set():
                    break
                fh.write(self.chunk)
                fh.flush()
                size += len(self.chunk)
                yield f"total_size={size}\n"
                yield f"out_time_us={(i + 1) * 1_000_000}\n"
                yield "progress=continue\n"
        if self.hold is not None:                     # émetteur toujours connecté jusqu'à l'arrêt
            self.terminated.wait(self.hold)
        yield "progress=end\n"

    def stderr_lines(self):
        yield from self._stderr

    def wait(self):
        return self.code

    def terminate(self):
        self.terminated.set()


@pytest.fixture
def env(ctx, file_sessions, tmp_path, monkeypatch):
    monkeypatch.setenv("INGEST_WORK_ROOT", str(tmp_path))
    monkeypatch.setenv("INGEST_MIN_FREE_BYTES", "1000")
    _, storage, _, queue = ctx
    Session = file_sessions
    with Session() as s:
        folder = create_folder(s, "Direct", None)
        source = IngestSource(name="Plateau A", protocol="srt", folder_id=folder.id, listen_port=9000,
                              config={"latency_ms": 120, "key_length": 16}, secret=SECRET,
                              max_duration_seconds=3600, max_bytes=10 ** 9)
        source.rec_requested = True                 # REC armé : chaque flux reçu est enregistré
        s.add(source)
        s.commit()
        ids = {"folder": folder.id, "source": source.id}
    monkeypatch.setattr(recorder_mod, "REC_POLL_SECONDS", 0.05)
    procs = []
    behaviour = {}

    def factory(args, **kw):
        p = FakeProcess(args, **{**behaviour, **kw})
        procs.append(p)
        return p
    free = {"bytes": 10 ** 12}
    rec = Recorder(Session, storage, queue, get_settings(), process_factory=factory, free_bytes=lambda: free["bytes"])
    return rec, Session, storage, queue, ids, procs, behaviour, free


def worker(rec, Session, sid):
    with Session() as s:
        return SourceWorker(rec, s.get(IngestSource, sid))


def recordings(Session):
    with Session() as s:
        return list(s.scalars(select(IngestRecording).order_by(IngestRecording.started_at)))


def _wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    raise AssertionError("condition non atteinte")


def _arm(Session, ids, on: bool):
    with Session() as s:
        s.get(IngestSource, ids["source"]).rec_requested = on
        s.commit()


def _state(Session, ids):
    with Session() as s:
        return s.get(IngestSource, ids["source"]).state


def test_stream_recorded_then_published_as_asset(env):
    rec, Session, storage, queue, ids, procs, _, _ = env
    assert worker(rec, Session, ids["source"]).listen_once() == 0
    [r] = recordings(Session)
    assert r.status == "finalizing" and r.end_reason == "sender_closed" and r.bytes_received == 4 * len(CHUNK)   # premier bloc compris
    assert r.duration_seconds > 0 and r.folder_id == ids["folder"]
    # la commande transmise : options SRT séparées de l'URL, copie sans réencodage vers le robinet (tube), sans
    # limite de durée (les limites s'appliquent à chaque enregistrement)
    args = procs[0].args
    assert args[args.index("-passphrase") + 1] == SECRET and "srt://0.0.0.0:9000" in args
    assert args[args.index("-c") + 1] == "copy" and "-t" not in args and args[-1].startswith("pipe:")
    assert args.index("-analyzeduration") < args.index("-i")                        # réception signalée vite
    assert args[args.index("-flush_packets") + 1] == "1"                              # fichier suivi en direct
    assert rec.finalize_pending() == 1
    [r] = recordings(Session)
    assert r.status == "completed" and r.local_path is None
    with Session() as s:
        asset = s.get(Asset, r.asset_id)
        assert asset.custom_metadata == [{"key": "Origine", "value": "REC"}]
        assert asset.folder_id == ids["folder"] and asset.mime_type == "video/mp2t" and asset.size_bytes == 4 * len(CHUNK)
        assert asset.title.startswith("Plateau A — ") and asset.filename.startswith("plateau-a-") and asset.filename.endswith(".ts")
    assert storage.objects[f"originals/{r.asset_id}"][0] == CHUNK * 4
    assert str(r.asset_id) in queue.r.lindex("mam:q:index", 0)                          # indexation demandée
    assert not os.listdir(get_settings().ingest_work_root)                             # fichier local supprimé
    with Session() as s:
        assert s.get(IngestSource, ids["source"]).state == "listening"


def test_finalize_is_idempotent(env):
    rec, Session, storage, _, ids, _, _, _ = env
    worker(rec, Session, ids["source"]).listen_once()
    [r] = recordings(Session)
    rec.finalize(r.id)
    with Session() as s:                         # relance forcée après succès : aucun second asset
        x = s.get(IngestRecording, r.id)
        x.status = "finalizing"
        s.commit()
    rec.finalize(r.id)
    with Session() as s:
        assert len(list(s.scalars(select(Asset)))) == 1
    assert len(storage.objects) == 1


def test_storage_outage_retried_then_failed_keeps_file(env):
    rec, Session, storage, _, ids, _, _, _ = env
    worker(rec, Session, ids["source"]).listen_once()
    storage.fail = True
    [r] = recordings(Session)
    for attempt in range(1, 6):
        with Session() as s:                     # on ignore le délai entre tentatives
            x = s.get(IngestRecording, r.id)
            x.updated_at = x.updated_at.replace(year=2000)
            s.commit()
        assert rec.finalize(r.id) is False
    [r] = recordings(Session)
    assert r.status == "failed" and r.attempts == 5 and "stockage" in r.error and os.path.exists(r.local_path)
    with Session() as s:
        assert not list(s.scalars(select(Asset)))
    # stockage revenu : relance (API) → même asset, pas de doublon
    storage.fail = False
    with Session() as s:
        x = s.get(IngestRecording, r.id)
        x.status, x.attempts = "finalizing", 0
        s.commit()
    assert rec.finalize(r.id) is True
    with Session() as s:
        assert [a.id for a in s.scalars(select(Asset))] == [r.asset_id]


def test_listener_error_reported_without_secret(env):
    rec, Session, _, _, ids, _, behaviour, _ = env
    behaviour.update(connect=False, code=1, stderr=[f"srt://0.0.0.0:9000?passphrase={SECRET}: Address already in use\n"])
    assert worker(rec, Session, ids["source"]).listen_once() > 0          # nouvel essai après une pause
    with Session() as s:
        src = s.get(IngestSource, ids["source"])
        assert src.state == "error" and "Address already in use" in src.state_message and SECRET not in src.state_message
    assert recordings(Session) == []


def test_srt_diagnostics():
    srt = get_connector("srt")
    assert "phrase secrète incorrecte" in srt.diagnose("SRT.cn: KMREQ/rcv: (snd) Rx process failure - BADSECRET")
    assert srt.diagnose("Input #0, mpegts, from 'srt://0.0.0.0:9000'") is None


def test_empty_stream_fails_without_asset(env):
    """Connexion sans donnée : ni signal, ni enregistrement. REC puis STOP avant le premier paquet PAT : enregistrement
    vide signalé en échec, sans média."""
    rec, Session, _, _, ids, _, behaviour, _ = env
    behaviour.update(chunk=b"", chunks=1)
    worker(rec, Session, ids["source"]).listen_once()
    assert recordings(Session) == []
    behaviour.update(chunk=bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\x00" * 184, chunks=3, gap=0.2)   # aucun PAT
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    _wait(lambda: recordings(Session))
    _arm(Session, ids, False)                                # STOP avant le moindre paquet enregistré
    t.join(5)
    rec.finalize_pending()
    [r] = recordings(Session)
    assert r.status == "failed" and r.error == "aucune donnée reçue"
    with Session() as s:
        assert not list(s.scalars(select(Asset)))


def test_limits_reported(env):
    rec, Session, _, _, ids, _, _, _ = env
    """Limite atteinte : l'enregistrement se termine ; REC toujours armé : un nouveau fichier commence aussitôt."""
    rec, Session, _, _, ids, _, behaviour, _ = env
    with Session() as s:
        s.get(IngestSource, ids["source"]).max_duration_seconds = 1
        s.commit()
    behaviour.update(chunks=50, gap=0.03)                     # ~1,5 s de flux
    worker(rec, Session, ids["source"]).listen_once()
    reasons = [r.end_reason for r in recordings(Session)]
    assert reasons[0] == "max_duration" and reasons[-1] == "sender_closed" and len(reasons) == 2
    with Session() as s:
        for r in s.scalars(select(IngestRecording)):
            s.delete(r)
        src = s.get(IngestSource, ids["source"])
        src.max_duration_seconds, src.max_bytes = 3600, 3000
        s.commit()
    behaviour.update(chunks=40, gap=0.05)                     # ~2 s : la limite est vue avant la fin du flux, même sur une machine lente
    worker(rec, Session, ids["source"]).listen_once()
    first = recordings(Session)[0]
    assert first.end_reason == "max_bytes" and first.bytes_received >= 3000


def test_srt_capture_without_size_limit():
    """Aucune limite de taille : pas d'option -fs ; la durée maximale (-t) reste appliquée."""
    srt = get_connector("srt")
    cfg = {"latency_ms": 120, "key_length": 16}
    args = srt.capture_args(9000, cfg, "phrase-secrete-42", "/ingest/r/stream.ts", 12 * 3600, None).args
    assert "-fs" not in args and args[args.index("-t") + 1] == str(12 * 3600)
    capped = srt.capture_args(9000, cfg, "phrase-secrete-42", "/ingest/r/stream.ts", 3600, 3000).args
    assert capped[capped.index("-fs") + 1] == "3000"


def test_low_disk_space(env):
    rec, Session, _, _, ids, procs, behaviour, free = env
    free["bytes"] = 10                                    # REC armé mais disque plein : écoute, aucun enregistrement
    behaviour.update(hold=0.5)
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    _wait(lambda: "espace disque insuffisant" in (_message(Session, ids) or ""))
    assert _state(Session, ids) == "connected"
    t.join(5)
    assert recordings(Session) == []
    calls = {"n": 0}

    def shrinking():                                       # pendant l'enregistrement : arrêt propre, fichier gardé
        calls["n"] += 1
        return 10 ** 12 if calls["n"] == 1 else 10
    rec._free_bytes = shrinking
    worker(rec, Session, ids["source"]).listen_once()
    assert recordings(Session)[0].end_reason == "disk_low"


def _message(Session, ids):
    with Session() as s:
        return s.get(IngestSource, ids["source"]).state_message


def test_stop_during_reception_keeps_what_was_received(env):
    rec, Session, _, _, ids, procs, behaviour, _ = env
    behaviour.update(hold=10)
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    for _ in range(100):
        if recordings(Session) and recordings(Session)[0].bytes_received:
            break
        time.sleep(0.02)
    time.sleep(0.5)                                              # les derniers blocs du flux arrivent
    w.stop("stopped")
    t.join(5)
    [r] = recordings(Session)
    assert r.status == "finalizing" and r.end_reason == "stopped" and r.bytes_received == 4 * len(CHUNK)


def test_recover_after_restart(env):
    rec, Session, _, _, ids, _, _, _ = env
    path = os.path.join(get_settings().ingest_work_root, "orphan.part")
    with open(path, "wb") as fh:
        fh.write(b"ts" * 100)
    with Session() as s:
        s.add(IngestRecording(source_id=ids["source"], source_name="Plateau A", protocol="srt", folder_id=ids["folder"],
                              status="receiving", local_path=path, asset_id=uuid.uuid4()))
        src = s.get(IngestSource, ids["source"])
        src.state = "receiving"
        s.commit()
    assert rec.recover() == 1
    [r] = recordings(Session)
    assert r.status == "finalizing" and r.end_reason == "service_restart"
    assert rec.finalize_pending() == 1


def test_supervision_starts_restarts_and_stops_workers(env, monkeypatch):
    rec, Session, _, queue, ids, _, behaviour, _ = env
    behaviour.update(connect=False, code=0)
    started = []
    monkeypatch.setattr(SourceWorker, "start", lambda self: started.append(self.revision))
    monkeypatch.setattr(SourceWorker, "is_alive", lambda self: True)
    monkeypatch.setattr(SourceWorker, "join", lambda self, timeout=None: None)
    rec.sync_workers()
    assert started == [1] and ids["source"] in rec.workers and queue.r.get("mam:ingest:heartbeat")
    with Session() as s:
        s.get(IngestSource, ids["source"]).revision = 2
        s.commit()
    rec.sync_workers()
    assert started == [1, 2]                                  # nouvelle configuration : écoute relancée
    with Session() as s:
        s.get(IngestSource, ids["source"]).enabled = False
        s.commit()
    rec.sync_workers()
    assert rec.workers == {}
    with Session() as s:
        assert s.get(IngestSource, ids["source"]).state == "stopped"


def test_connector_registry_is_extensible():
    from mam.ingest.connectors import CaptureSpec, StreamConnector, ValidatedConfig, protocols, register

    class Dummy(StreamConnector):
        protocol, label, transport = "dummy-test", "Test", "udp"
        output_extension, output_mime = "ts", "video/mp2t"

        def validate(self, data, *, current, has_secret, ports_in_use):
            return ValidatedConfig(listen_port=None, config={})

        def capture_args(self, *a):
            return CaptureSpec(args=["-i", "x", a[3]])
    register(Dummy())
    assert get_connector("dummy-test").label == "Test" and "dummy-test" in [c.protocol for c in protocols()]
    with pytest.raises(ValueError):
        register(Dummy())


# --- Vrai flux SRT ----------------------------------------------------------------------------------

def _has_srt() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-protocols"], capture_output=True, text=True).stdout
    return " srt" in out or "\n  srt" in out


@pytest.mark.skipif(not _has_srt(), reason="FFmpeg avec SRT requis")
def test_real_srt_stream_recorded_and_wrong_passphrase_refused(env):
    rec, Session, storage, _, ids, _, _, _ = env
    rec.process_factory = Process
    port = 19555
    with Session() as s:
        s.get(IngestSource, ids["source"]).listen_port = port
        s.commit()
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()

    def send(passphrase, seconds):
        return subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=25",
             "-f", "lavfi", "-i", f"sine=duration={seconds}", "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
             "-c:a", "aac", "-f", "mpegts", "-passphrase", passphrase, "-pbkeylen", "16",
             f"srt://127.0.0.1:{port}?mode=caller&linger=5"], capture_output=True, timeout=30)
    time.sleep(1)
    send("mauvaise-phrase-xx", 1)                           # refusée : rien n'est enregistré
    time.sleep(0.5)
    with Session() as s:
        assert "phrase secrète incorrecte" in (s.get(IngestSource, ids["source"]).state_message or "")
    assert recordings(Session) == []
    send(SECRET, 3)
    t.join(20)
    assert not t.is_alive()
    [r] = recordings(Session)
    assert r.status == "finalizing" and r.end_reason == "sender_closed" and r.bytes_received > 10_000
    assert r.duration_seconds >= 2.0
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", r.local_path],
                           capture_output=True, text=True)
    assert 2.8 <= float(probe.stdout.split()[0]) <= 3.3      # rien de perdu : les 3 s envoyées sont dans le fichier
    assert rec.finalize_pending() == 1
    [r] = recordings(Session)
    data = storage.objects[f"originals/{r.asset_id}"][0]
    assert data[0] == 0x47                                   # MPEG-TS (octet de synchronisation)


@pytest.mark.skipif(not _has_srt(), reason="FFmpeg avec SRT requis")
def test_listener_dies_with_its_parent(tmp_path):
    """Service tué brutalement : l'écouteur FFmpeg s'arrête aussi (port libéré, pas d'orphelin)."""
    import sys
    script = ("import time; from mam.ingest.recorder import Process\n"
              "p = Process(['-mode', 'listener', '-passphrase', 'phrase-secrete-42', '-i', 'srt://0.0.0.0:19561', "
              f"'-c', 'copy', '-f', 'mpegts', r'{tmp_path / 'o.ts'}'])\n"
              "print(p.p.pid, flush=True); time.sleep(60)\n")
    parent = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    child = int(parent.stdout.readline())
    os.kill(child, 0)                                        # écouteur lancé
    parent.kill()
    parent.wait()
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(child, 9)
    pytest.fail("écouteur FFmpeg orphelin après la mort du service")


@pytest.mark.skipif(not _has_srt(), reason="FFmpeg avec SRT requis")
def test_listener_stops_even_if_spawning_thread_blocked_signals(tmp_path):
    """Masque de signaux hérité du fil appelant (tout bloqué) : l'écouteur doit quand même s'arrêter sur SIGTERM."""
    import signal as sig
    result = {}

    def spawn():
        sig.pthread_sigmask(sig.SIG_BLOCK, set(sig.valid_signals()) - {sig.SIGKILL, sig.SIGSTOP})
        result["p"] = Process(["-mode", "listener", "-passphrase", "phrase-secrete-42", "-i", "srt://0.0.0.0:19562",
                               "-c", "copy", "-f", "mpegts", str(tmp_path / "o.ts")])
    t = threading.Thread(target=spawn)
    t.start()
    t.join()
    p = result["p"]
    blocked = int(next(l for l in open(f"/proc/{p.p.pid}/status") if l.startswith("SigBlk")).split()[1], 16)
    assert not blocked & (1 << (sig.SIGTERM - 1))
    started = time.monotonic()
    p.terminate()
    assert p.p.poll() is not None and time.monotonic() - started < 5          # arrêt par SIGTERM, sans SIGKILL


# --- REC / STOP ------------------------------------------------------------------------------------------

def test_signal_without_rec_records_nothing(env):
    """Écoute permanente : un émetteur connecté sans REC est signalé (« connected »), rien n'est écrit."""
    rec, Session, _, _, ids, _, behaviour, _ = env
    _arm(Session, ids, False)
    behaviour.update(hold=0.4)
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    _wait(lambda: _state(Session, ids) == "connected")
    t.join(5)
    assert recordings(Session) == [] and _state(Session, ids) == "listening"
    assert not [f for _, _, files in os.walk(get_settings().ingest_work_root) for f in files]


def test_rec_stop_rec_during_one_connection(env):
    """REC en cours de flux → enregistrement ; STOP → terminé (« rec_stopped »), l'émetteur reste connecté ;
    nouveau REC → second enregistrement ; fin du flux → « sender_closed ». Chaque fichier commence sur un PAT."""
    rec, Session, _, _, ids, _, behaviour, _ = env
    _arm(Session, ids, False)
    behaviour.update(chunks=400, gap=0.01, lead=0.05)
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    _wait(lambda: _state(Session, ids) == "connected")
    time.sleep(0.2)
    assert recordings(Session) == []
    _arm(Session, ids, True)
    _wait(lambda: recordings(Session) and _state(Session, ids) == "receiving")
    time.sleep(0.4)
    _arm(Session, ids, False)
    _wait(lambda: recordings(Session)[0].status == "finalizing")
    _wait(lambda: _state(Session, ids) == "connected")
    first = recordings(Session)[0]
    assert first.end_reason == "rec_stopped" and first.bytes_received > 0 and first.bytes_received % 188 == 0
    _arm(Session, ids, True)
    _wait(lambda: len(recordings(Session)) == 2)
    t.join(10)
    first, second = recordings(Session)
    assert second.end_reason == "sender_closed" and second.bytes_received % 188 == 0
    for r in (first, second):
        with open(r.local_path, "rb") as fh:
            assert is_pat(fh.read(4))                          # fichier lisible dès son début
    assert rec.finalize_pending() == 2


def test_gate_cuts_on_ts_packets():
    clock = {"t": 0.0}
    gate = RecordingGate(clock=lambda: clock["t"])
    data = CHUNK * 3
    gate.feed(data[:100])                                       # hors enregistrement : rien n'est gardé
    assert gate.received == 100 and not gate.recording


def test_gate_starts_on_pat_and_ends_on_packet_boundary(tmp_path):
    clock = {"t": 0.0}
    gate = RecordingGate(clock=lambda: clock["t"])
    stream = CHUNK * 4
    gate.feed(stream[:300])                                     # connexion : flux déjà en cours, bloc non aligné
    gate.release()                                              # REC non armé à la connexion
    gate.start(str(tmp_path / "a.ts"))
    gate.feed(stream[300:1000])                                 # PAT suivant à 940 : début de l'enregistrement
    clock["t"] = 1.5
    gate.feed(stream[1000:2000])                                # 1000 octets → fin coupée au milieu d'un paquet
    size, duration = gate.stop()
    data = (tmp_path / "a.ts").read_bytes()
    assert size == len(data) and size % 188 == 0 and data == stream[940:940 + size] and is_pat(data)
    assert duration == 1.5


def test_gate_keeps_what_arrives_before_an_armed_recording_starts(tmp_path):
    """REC déjà armé : rien ne manque entre la connexion et le début, ni entre deux fichiers (limite de durée)."""
    clock = {"t": 0.0}
    gate = RecordingGate(clock=lambda: clock["t"])
    stream = CHUNK * 6
    gate.feed(stream[:1000])
    clock["t"] = 0.5
    gate.start(str(tmp_path / "a.ts"))
    gate.feed(stream[1000:len(CHUNK) * 3 + 70])                  # coupé au milieu d'un paquet
    clock["t"] = 1.0
    size, duration = gate.stop()
    assert (size, duration) == (len(CHUNK) * 3, 0.5)             # de la connexion au dernier octet reçu, sans l'attente qui suit
    gate.feed(stream[len(CHUNK) * 3 + 70:len(CHUNK) * 4])
    gate.start(str(tmp_path / "b.ts"))
    gate.feed(stream[len(CHUNK) * 4:])
    gate.stop()
    assert (tmp_path / "a.ts").read_bytes() + (tmp_path / "b.ts").read_bytes() == stream


def test_gate_memory_is_bounded(monkeypatch, tmp_path):
    from mam.ingest import gate as g
    monkeypatch.setattr(g, "HOLD_BYTES", 4 * len(CHUNK))
    clock = {"t": 0.0}
    gate = RecordingGate(clock=lambda: clock["t"])
    for _ in range(50):
        gate.feed(CHUNK)
    assert gate._hold is None
    late = RecordingGate(clock=lambda: clock["t"])
    late.feed(CHUNK)
    clock["t"] = g.HOLD_SECONDS + 1
    late.feed(CHUNK)
    assert late._hold is None


def test_gate_without_pat_starts_on_packet_boundary(tmp_path):
    clock = {"t": 0.0}
    gate = RecordingGate(clock=lambda: clock["t"])
    null = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\x00" * 184
    gate.feed(null[:50])
    gate.release()
    gate.start(str(tmp_path / "b.ts"))
    gate.feed(null[50:] + null)                                 # pas de PAT : on attend…
    assert gate.stats() == (0, None)
    clock["t"] = PAT_WAIT_SECONDS
    gate.feed(null * 2)                                         # … puis frontière de paquet
    size, _ = gate.stop()
    assert size == 2 * 188 and (tmp_path / "b.ts").read_bytes() == null * 2


@pytest.mark.skipif(not _has_srt(), reason="FFmpeg avec SRT requis")
def test_real_srt_stream_rec_then_stop_keeps_sender_connected(env):
    """Vrai flux SRT : sans REC, signal présent et rien d'écrit ; REC en cours de flux → enregistrement MPEG-TS
    lisible ; STOP → terminé, l'émetteur reste connecté (pas de reconnexion)."""
    rec, Session, storage, _, ids, _, _, _ = env
    rec.process_factory = Process
    _arm(Session, ids, False)
    port = 19556
    with Session() as s:
        s.get(IngestSource, ids["source"]).listen_port = port
        s.commit()
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    time.sleep(1)
    sender = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc=duration=6:size=320x240:rate=25",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-f", "mpegts", "-passphrase", SECRET, "-pbkeylen", "16",
         f"srt://127.0.0.1:{port}?mode=caller"])
    _wait(lambda: _state(Session, ids) == "connected", 10)
    time.sleep(1)
    assert recordings(Session) == []
    _arm(Session, ids, True)
    _wait(lambda: _state(Session, ids) == "receiving", 5)
    time.sleep(2)
    _arm(Session, ids, False)
    _wait(lambda: recordings(Session)[0].status == "finalizing", 5)
    assert sender.poll() is None                                  # émetteur toujours connecté après STOP
    sender.wait(15)
    t.join(10)
    [r] = recordings(Session)
    assert r.end_reason == "rec_stopped" and 1.0 <= r.duration_seconds <= 3.5 and r.bytes_received > 10_000
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", r.local_path],
                           capture_output=True, text=True)
    assert set(probe.stdout.split()) == {"h264"}             # FFmpeg 7 liste aussi les flux de chaque programme


def _h264():
    names = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout if shutil.which("ffmpeg") else ""
    return next((n for n in ("libx264", "libopenh264") if n in names), None)


@pytest.mark.skipif(not _h264(), reason="FFmpeg avec un encodeur H.264 requis")
def test_real_rtmp_wrong_key_refused_then_rec_and_stop(env):
    """Vrai flux RTMP : mauvaise clé refusée, signalée et rien d'enregistré même REC armé ; bonne clé sur la même écoute →
    REC / STOP comme en SRT, l'émetteur reste connecté ; arrêt de la source → port rendu."""
    rec, Session, _, _, ids, _, _, _ = env
    rec.process_factory = Process
    key, port = "cle-de-flux-0123456789", 19557
    with Session() as s:
        src = s.get(IngestSource, ids["source"])
        src.protocol, src.listen_port, src.config, src.secret = "rtmp", port, {}, key
        s.commit()
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.run)
    t.start()

    def send(with_key, seconds):
        return subprocess.Popen(["ffmpeg", "-nostdin", "-v", "quiet", "-re", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=25",
                                 "-c:v", _h264(), "-b:v", "500k", "-g", "25", "-f", "flv", f"rtmp://127.0.0.1:{port}/live/{with_key}"])
    try:
        time.sleep(1.5)
        assert send("mauvaise-cle-0123456789", 3).wait(15) != 0
        _wait(lambda: "clé de flux incorrecte" in (_message(Session, ids) or ""), 5)
        assert "mauvaise" not in _message(Session, ids) and recordings(Session) == [] and _state(Session, ids) == "listening"
        sender = send(key, 9)
        _wait(lambda: _state(Session, ids) == "receiving", 10)
        time.sleep(2)
        _arm(Session, ids, False)
        _wait(lambda: recordings(Session)[0].status == "finalizing", 5)
        _wait(lambda: _state(Session, ids) == "connected", 5)
        assert sender.poll() is None
        sender.wait(15)
        _wait(lambda: _state(Session, ids) == "listening", 5)               # prête pour une reconnexion
    finally:
        w.stop()
        t.join(15)
    assert not t.is_alive()
    [r] = recordings(Session)
    assert r.end_reason == "rec_stopped" and r.duration_seconds >= 1 and r.bytes_received > 10_000
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", r.local_path], capture_output=True, text=True)
    assert "h264" in probe.stdout
    with socket.socket() as probe_port:
        assert probe_port.connect_ex(("127.0.0.1", port)) != 0


def test_rtmp_port_already_used_is_explained(env):
    rec, Session, _, _, ids, _, _, _ = env
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg absent")
    rec.process_factory = Process
    with socket.create_server(("0.0.0.0", 0)) as busy, Session() as s:
        src = s.get(IngestSource, ids["source"])
        src.protocol, src.listen_port, src.config, src.secret = "rtmp", busy.getsockname()[1], {}, "cle-de-flux-0123456789"
        s.commit()
        assert worker(rec, Session, ids["source"]).listen_once() > 0
    assert _state(Session, ids) == "error" and "port déjà utilisé" in _message(Session, ids)


# --- Planification ---------------------------------------------------------------------------------------

def _schedule(Session, ids, start, seconds, **kw):
    from datetime import timedelta

    from mam.models import IngestSchedule
    with Session() as s:
        x = IngestSchedule(source_id=ids["source"], title=kw.pop("title", "JT 13h"), starts_at=start,
                           ends_at=start + timedelta(seconds=seconds), timezone="Europe/Paris", **kw)
        s.add(x)
        s.commit()
        return x.id


def test_scheduled_slot_recorded_with_title_metadata_then_ends(env):
    """Créneau planifié (REC manuel non armé) : l'enregistrement commence au début du créneau, porte son titre et
    ses métadonnées, et finit à la fin du créneau (« schedule_end ») alors que l'émetteur reste connecté."""
    from datetime import datetime, timedelta, timezone
    rec, Session, storage, _, ids, _, behaviour, _ = env
    _arm(Session, ids, False)
    start = datetime.now(timezone.utc) + timedelta(seconds=0.6)
    sid = _schedule(Session, ids, start, 1, custom_metadata=[{"key": "Émission", "value": "Le 13h"}])
    rec.load_schedules()
    behaviour.update(chunks=150, gap=0.02, lead=0.05)                 # ~3 s de flux
    worker(rec, Session, ids["source"]).listen_once()
    [r] = recordings(Session)
    assert r.schedule_id == sid and r.end_reason == "schedule_end" and r.title == "JT 13h"
    assert r.started_at.replace(tzinfo=timezone.utc) >= start - timedelta(seconds=0.1)
    assert 0.5 <= r.duration_seconds <= 1.6 and r.bytes_received % 188 == 0
    assert rec.finalize_pending() == 1
    with Session() as s:
        asset = s.get(Asset, recordings(Session)[0].asset_id)
        assert asset.title.startswith("JT 13h — ") and asset.custom_metadata == [
            {"key": "Origine", "value": "REC"}, {"key": "Émission", "value": "Le 13h"}]


def test_stop_during_slot_skips_occurrence(env):
    from datetime import datetime, timedelta, timezone

    from mam.ingest.schedule import iso
    from mam.models import IngestSchedule
    rec, Session, _, _, ids, _, behaviour, _ = env
    _arm(Session, ids, False)
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
    sid = _schedule(Session, ids, start, 60)
    rec.load_schedules()
    behaviour.update(chunks=200, gap=0.02, lead=0.05)
    w = worker(rec, Session, ids["source"])
    t = threading.Thread(target=w.listen_once)
    t.start()
    _wait(lambda: _state(Session, ids) == "receiving")
    with Session() as s:                                               # STOP (API) : occurrence annulée
        s.get(IngestSchedule, sid).skipped = [iso(start)]
        s.commit()
    rec.load_schedules()
    _wait(lambda: recordings(Session)[0].status == "finalizing")
    t.join(10)
    assert [r.end_reason for r in recordings(Session)] == ["rec_stopped"]


def test_srt_listening_holds_no_database_transaction(env, monkeypatch):
    """L'écoute SRT dure des heures : aucune session (donc aucune transaction) n'est ouverte pendant ce temps, sinon
    PostgreSQL la coupe (idle_in_transaction_session_timeout) et l'écoute finit en erreur."""
    rec, Session, storage, queue, ids, procs, _, _ = env
    opened = []
    real = rec.session

    class Tracked:
        def __enter__(self):
            self.s = real().__enter__()
            opened.append(self)
            return self.s

        def __exit__(self, *exc):
            opened.remove(self)
            return self.s.__exit__(*exc)

    monkeypatch.setattr(rec, "session", lambda: Tracked())
    seen = []
    monkeypatch.setattr(SourceWorker, "listen_gated", lambda self, connector, source: seen.append((len(opened), source.name)) or 0)
    assert worker(rec, Session, ids["source"]).listen_once() == 0
    assert seen and seen[0][0] == 0 and seen[0][1]


def test_startup_waits_for_postgres_instead_of_exiting(monkeypatch):
    """Déploiement : PostgreSQL redémarré en même temps que l'ingest. La reprise au démarrage est réessayée (pas de sortie
    du processus, sinon Swarm annule la mise à jour et revient à l'ancienne version)."""
    import threading
    from mam.ingest.recorder import Recorder
    rec = Recorder.__new__(Recorder)
    calls = []

    def recover():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("connection refused")
        return 2
    rec.recover = recover
    rec.DB_RETRY_SECONDS = 0
    assert rec._recover_when_db_ready(threading.Event()) == 2 and len(calls) == 3
    stopped = threading.Event()
    stopped.set()
    assert rec._recover_when_db_ready(stopped) == 0                     # arrêt demandé : pas d'attente sans fin


def test_rec_mark_is_always_written_and_never_replaces_a_typed_origin():
    from mam.ingest.recorder import with_rec_mark
    rec = {"key": "Origine", "value": "REC"}
    assert with_rec_mark(None) == with_rec_mark([]) == [rec]
    typed = [{"key": "origine ", "value": "Agence"}]
    assert with_rec_mark(typed) == [{"key": "Enregistrement", "value": "REC"}, *typed]
    assert len(typed) == 1                                        # la planification n'est pas modifiée
