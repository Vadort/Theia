"""Transcription Whisper sur GPU NVIDIA (CUDA) : essai réel du lanceur (/cuda), conteneur de transcription muni du GPU
(moins de places qu'un grand conteneur CPU), refus du GPU aux autres scripts ; GPU détecté obligatoire (pas de CPU)."""
import json
import os
import uuid

import pytest
from sqlalchemy import select

from mam.models import Asset
from mam.transcoder.nvenc import NvencDetector, NvencStatus
from mam.workflows import media, whisper_job
from tests.test_workflow_advanced import start
from tests.test_workflow_media import H264, media_world, one_run, steps_of, work  # noqa: F401
from tests.test_workflows import link, node, world  # noqa: F401


def _launcher(monkeypatch, stdout="cuda ok\n", code=0, stderr=""):
    from mam.launcher.main import Launcher, Settings
    from test_launcher import FakeBackend
    monkeypatch.setenv("LAUNCHER_TOKEN", "x")
    monkeypatch.setenv("FFMPEG_MAX_CONTAINERS", "4")
    backend = FakeBackend(ncpu=4, mem=11 * 1024 ** 3)
    backend.stdout_tail = lambda cid: stdout
    backend.exit_code = code
    backend.stderr_tail = lambda cid: stderr
    return Launcher(backend, Settings()), backend


def _transcription(job_id, gpu=True, **kw):
    from mam.launcher.main import JobIn
    return JobIn(job_id=job_id, tool="python3", args=["-I", "-B", f"/work/{job_id}/wrapper.py"], timeout_s=60,
                 size="large", gpu=gpu, gpu_api="cuda", **kw)


def test_launcher_checks_whisper_on_gpu_in_a_real_trial_container(monkeypatch):
    launcher, backend = _launcher(monkeypatch)
    st = launcher.cuda_status()
    assert st["available"] is True and "Whisper" in st["reason"]
    spec = backend.specs[-1]
    assert spec["entrypoint"] == ["python3"] and spec["command"] == whisper_job.GPU_CHECK_ARGS
    assert spec["host_config"]["device_requests"][0]["driver"] == "nvidia"
    assert spec["host_config"]["mounts"] == [] and spec["host_config"]["network_mode"] == "none"
    assert spec["host_config"]["mem_limit"] == 1536 * 1024 ** 2 and spec["host_config"]["nano_cpus"] == int(1e9)
    assert backend.containers == {}                                             # conteneur d'essai supprimé


def test_gpu_transcription_takes_fewer_places_than_a_cpu_one(monkeypatch):
    launcher, backend = _launcher(monkeypatch)
    jid = uuid.uuid4()
    assert launcher.weight(_transcription(jid)) == 2                           # 1536m / 768m
    assert launcher.weight(_transcription(jid, gpu=False)) == 4                # 3g / 768m
    launcher.start(_transcription(jid))
    spec = backend.specs[-1]
    assert "device_requests" in spec["host_config"] and spec["host_config"]["mem_limit"] == 1536 * 1024 ** 2
    # 2 places prises : 2 autres jobs passent, pas un 3e.
    from mam.launcher.main import JobIn
    for _ in range(2):
        j = uuid.uuid4()
        launcher.start(JobIn(job_id=j, args=["-i", f"/work/{j}/s", "-f", "null", "-"], timeout_s=60))
    j = uuid.uuid4()
    with pytest.raises(Exception) as e:
        launcher.start(JobIn(job_id=j, args=["-i", f"/work/{j}/s", "-f", "null", "-"], timeout_s=60))
    assert getattr(e.value, "status_code", None) == 429


def test_gpu_refused_to_other_scripts_and_when_the_trial_fails(monkeypatch):
    from mam.launcher.main import JobIn
    launcher, _ = _launcher(monkeypatch, stdout="", code=1,
                            stderr="Traceback ...\nRuntimeError: Library libcublas.so.12 is not found or cannot be loaded")
    st = launcher.cuda_status()
    assert st["available"] is False and "bibliothèques CUDA absentes" in st["reason"]
    jid = uuid.uuid4()
    with pytest.raises(Exception) as e:
        launcher.start(_transcription(jid))
    assert getattr(e.value, "status_code", None) == 409 and "Whisper CUDA" in e.value.detail
    for bad in ({"size": "normal"}, {"gpu_api": "nvenc", "size": "large"}):
        job = JobIn(job_id=jid, tool="python3", args=["-I", "-B", f"/work/{jid}/wrapper.py"], timeout_s=60, gpu=True,
                    **{"gpu_api": "cuda", **bad})
        with pytest.raises(Exception) as e:
            launcher.validate(job)
        assert getattr(e.value, "status_code", None) == 422
    monkeypatch.setenv("FFMPEG_WHISPER_GPU", "off")
    off, _ = _launcher(monkeypatch)
    assert off.cuda_status()["reason"] == "Whisper CUDA désactivé (FFMPEG_WHISPER_GPU=off)"


def _transcribe_world(media_world, detector, fake_container):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    start(client, h, ids, Session, [node("tr", "media.transcribe", language="fr", format="vtt")], [link("t", "tr")])
    with Session() as s:
        a = s.scalars(select(Asset)).one()
        base.objects[a.storage_key] = (b"ORIGINAL", "video/mp4")
    r = media.MediaRunner(Session, storage, str(tmp), ffmpeg=lambda *a, **k: None,
                          probe=lambda p, t: {"streams": H264, "format": {"duration": "12"}}, require_mount=False,
                          script_runner=fake_container, whisper_gpu=detector)
    work(Session, r)
    run = one_run(Session)
    return run, steps_of(Session, run.id)["tr"]


def test_transcription_runs_on_gpu_when_the_trial_succeeded(media_world):
    calls = []

    def fake_container(work, timeout, **options):
        calls.append((options, json.load(open(os.path.join(work, "params.json")))["device"]))
        whisper_job.write_outputs(work, [{"start": 0, "end": 2, "text": "Bonjour"}], "fr", 2.0, 1.0)
    detector = NvencDetector(lambda: NvencStatus(True, "ok", 0.0), name="Whisper CUDA")
    run, st = _transcribe_world(media_world, detector, fake_container)
    assert run.status == "succeeded", st.error
    assert calls == [({"size": "large", "gpu": True}, "cuda")]


def test_gpu_failure_fails_the_transcription_clearly_without_cpu_retry(media_world):
    from mam.transcoder.remote import LauncherError
    calls = []

    def fake_container(work, timeout, **options):
        calls.append(json.load(open(os.path.join(work, "params.json")))["device"])
        with open(os.path.join(work, "output.log"), "w") as f:
            f.write("CUDA failed with error out of memory")
        raise LauncherError("python3 code 1")
    detector = NvencDetector(lambda: NvencStatus(True, "ok", 0.0), name="Whisper CUDA", ttl=3600)
    run, st = _transcribe_world(media_world, detector, fake_container)
    assert run.status == "failed" and "out of memory" in st.error
    assert calls == ["cuda"]


def test_without_a_detected_gpu_the_transcription_fails_and_says_why(media_world):
    calls = []

    def fake_container(work, timeout, **options):
        calls.append(options)
    detector = NvencDetector(lambda: NvencStatus(False, "aucun GPU NVIDIA attribuable aux conteneurs", 0.0),
                             name="Whisper CUDA")
    run, st = _transcribe_world(media_world, detector, fake_container)
    assert run.status == "failed" and calls == []
    assert "GPU NVIDIA détecté est obligatoire" in st.error and "aucun GPU NVIDIA attribuable" in st.error


def test_without_gpu_detection_configured_the_transcription_fails(media_world):
    run, st = _transcribe_world(media_world, None, lambda work, timeout, **o: None)
    assert run.status == "failed" and "GPU NVIDIA détecté est obligatoire" in st.error


# --- Son lu par tranches : mémoire indépendante de la durée (30 min : conteneur tué, code 137) ------------------------

def _fake_ffmpeg(tmp_path, samples, code=0):
    raw, tool = tmp_path / "son.f32", tmp_path / "ffmpeg"
    samples.astype("float32").tofile(raw)
    tool.write_text(f'#!/bin/sh\ncat "{raw}"\necho "son abîmé" >&2\nexit {code}\n')
    tool.chmod(0o755)
    return str(tool)


def test_audio_chunks_cut_on_silence_and_lose_nothing(tmp_path):
    np = pytest.importorskip("numpy")
    rate = whisper_job.RATE
    audio = np.random.default_rng(1).uniform(0.2, 0.9, 25 * rate).astype("float32")
    for quiet in (8, 17):                                         # une seconde de silence à 8 s et à 17 s
        audio[quiet * rate:(quiet + 1) * rate] = 0
    chunks = list(whisper_job.audio_chunks("x", _fake_ffmpeg(tmp_path, audio), seconds=10, search=4))
    assert len(chunks) == 3 and all(len(c) <= 10 * rate for _, c in chunks)
    assert 8 <= chunks[1][0] <= 9 and 17 <= chunks[2][0] <= 18
    assert np.array_equal(np.concatenate([c for _, c in chunks]), audio)
    assert [o for o, _ in chunks] == [0, len(chunks[0][1]) / rate, (len(chunks[0][1]) + len(chunks[1][1])) / rate]


def test_audio_chunks_short_exact_empty_and_broken(tmp_path):
    np = pytest.importorskip("numpy")
    rate = whisper_job.RATE
    run = lambda n, code=0: list(whisper_job.audio_chunks(  # noqa: E731
        "x", _fake_ffmpeg(tmp_path, np.ones(n), code), seconds=10, search=4))
    assert [len(c) for _, c in run(3 * rate)] == [3 * rate]
    assert sum(len(c) for _, c in run(10 * rate)) == 10 * rate    # durée d'une tranche exactement
    with pytest.raises(RuntimeError, match="aucune piste son"):
        run(0)
    with pytest.raises(RuntimeError, match="son abîmé"):
        run(3 * rate, code=1)


def test_transcription_keeps_language_and_shifts_times(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    from types import SimpleNamespace as NS
    asked = []

    class Model:
        def transcribe(self, audio, language, **kw):
            asked.append(language)
            n = len(asked)                                        # 1re tranche : générique sans parole, langue au hasard
            return iter([] if n == 1 else [NS(start=1.0, end=2.0, text=f" partie {n}")]), NS(language="en" if n == 1 else "fr")
    monkeypatch.setattr(whisper_job, "load_model", lambda *a: Model())
    monkeypatch.setattr(whisper_job, "audio_chunks", lambda path: iter([(0.0, np.zeros(160000)), (600.0, np.zeros(160000)),
                                                                        (1200.0, np.zeros(16000))]))
    (tmp_path / "params.json").write_text(json.dumps({"input": "x", "language": "auto", "device": "cuda"}))
    whisper_job.main(str(tmp_path))
    result = json.loads((tmp_path / "result.json").read_text())
    assert asked == [None, None, "fr"] and result["language"] == "fr" and result["duration"] == 1201 and result["segments"] == 2
    assert "00:10:01,000 --> 00:10:02,000" in (tmp_path / "transcript.srt").read_text()
    assert "00:20:01,000" in (tmp_path / "transcript.srt").read_text()
