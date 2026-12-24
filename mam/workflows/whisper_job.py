"""Transcription (brique « Transcription ») : exécutée DANS le conteneur jetable du travail (sans réseau, lecture
seule, grand conteneur), avec faster-whisper (MIT) et un modèle Whisper (MIT) intégrés à l'image media
(/opt/whisper). Lit params.json, écrit transcript.srt, transcript.vtt, transcript.txt et result.json."""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import tempfile
import time

WHISPER_ROOT = "/opt/whisper"
RATE = 16000
MAX_ROWS = 20_000                                # phrases minutées gardées pour la fiche du média
CHUNK_SECONDS = 600                              # tranche transcrite en une fois (mémoire constante)
CUT_SEARCH_SECONDS = 30                          # la coupe est cherchée dans la fin de la tranche
# Essai CUDA du lanceur (python3 de l'image media) : arguments fixes, jamais fournis par un appelant.
GPU_CHECK_ARGS = ["-I", "-B", "-c", "from mam.workflows.whisper_job import gpu_check; gpu_check()"]
MODELS = {"base": "Base (rapide)", "small": "Small (plus précis, plus lent)"}
LANGUAGES = {"auto": "Détection automatique", "fr": "Français", "en": "Anglais", "es": "Espagnol", "de": "Allemand",
             "it": "Italien", "pt": "Portugais", "nl": "Néerlandais", "ar": "Arabe", "zh": "Chinois", "ja": "Japonais",
             "ru": "Russe", "eu": "Basque", "ca": "Catalan", "br": "Breton", "oc": "Occitan"}


def _ts(seconds: float, sep: str) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def to_srt(segments: list[dict]) -> str:
    return "".join(f"{i}\n{_ts(s['start'], ',')} --> {_ts(s['end'], ',')}\n{s['text'].strip()}\n\n"
                   for i, s in enumerate(segments, 1))


def to_vtt(segments: list[dict]) -> str:
    return "WEBVTT\n\n" + "".join(f"{_ts(s['start'], '.')} --> {_ts(s['end'], '.')}\n{s['text'].strip()}\n\n"
                                  for s in segments)


def write_outputs(work: str, segments: list[dict], language: str | None, duration: float | None, seconds: float) -> dict:
    text = " ".join(s["text"].strip() for s in segments).strip()
    for name, content in (("transcript.srt", to_srt(segments)), ("transcript.vtt", to_vtt(segments)),
                          ("transcript.txt", text + "\n")):
        with open(os.path.join(work, name), "w", encoding="utf-8") as f:
            f.write(content)
    result = {"language": language, "segments": len(segments), "duration": duration, "seconds": round(seconds, 1),
              "words": len(text.split()), "text": text[:200_000],
              "rows": [[round(s["start"], 2), round(s["end"], 2), s["text"].strip()] for s in segments[:MAX_ROWS]]}
    with open(os.path.join(work, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f)
    return result


def _quiet_cut(audio, window: int, frame: int = 3200) -> int:
    """Échantillon où couper : milieu de l'instant (0,2 s) le plus calme des `window` derniers échantillons."""
    import numpy as np
    start = max(0, len(audio) - window)
    n = (len(audio) - start) // frame
    if n < 2:
        return len(audio)
    energy = np.square(audio[start:start + n * frame].reshape(n, frame)).mean(axis=1)
    return start + int(energy.argmin()) * frame + frame // 2


def audio_chunks(path: str, ffmpeg: str = "ffmpeg", seconds: int = CHUNK_SECONDS, search: int = CUT_SEARCH_SECONDS):
    """Son en mono 16 kHz float32 décodé en flux par FFmpeg (celui de l'image media), rendu par tranches (début en
    secondes, échantillons). Whisper calcule le spectre de tout le son reçu en une fois : environ 1,5 Go pour 30 min,
    conteneur tué (code 137, constaté en production). Par tranches, la mémoire ne dépend plus de la durée. Coupe sur
    l'instant le plus calme de la fin de la tranche, pour ne pas couper un mot."""
    import numpy as np
    size, window, smallest = seconds * RATE, search * RATE, RATE // 10
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen([ffmpeg, "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar",
                                 str(RATE), "-f", "f32le", "-"], stdout=subprocess.PIPE, stderr=err)
        try:
            rest, offset = np.empty(0, dtype=np.float32), 0
            while True:
                want = (size - len(rest)) * 4
                raw = proc.stdout.read(want)                      # bloquant : moins que demandé = fin du son
                audio = np.concatenate((rest, np.frombuffer(raw[:len(raw) // 4 * 4], dtype=np.float32)))
                last = len(raw) < want
                del raw
                cut = len(audio) if last else _quiet_cut(audio, window)
                if cut >= smallest or (last and offset == 0 and cut):
                    yield offset / RATE, audio[:cut]
                if last:
                    offset += cut
                    break
                rest, offset = audio[cut:].copy(), offset + cut
            code = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if code != 0:
            err.seek(0)
            raise RuntimeError(f"son illisible : {err.read().decode(errors='replace')[-400:]}")
        if not offset:
            raise RuntimeError("aucune piste son à transcrire")


def _env() -> None:
    for path in glob.glob(f"{WHISPER_ROOT}/lib/python3*/site-packages"):
        sys.path.insert(0, path)
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HOME="/tmp", XDG_CACHE_HOME="/tmp")


def load_model(name: str, device: str, threads: int = 2):
    """Modèle Whisper intégré à l'image : sur le GPU NVIDIA (CUDA, int8 : Pascal compute 6.1 et plus ; bibliothèques
    cuBLAS de /opt/whisper, LD_LIBRARY_PATH de l'image) ou sur le CPU (int8)."""
    from faster_whisper import WhisperModel
    model_dir = os.path.join(WHISPER_ROOT, "models", name if name in MODELS else "base")
    if device == "cuda":
        return WhisperModel(model_dir, device="cuda", compute_type="int8")
    return WhisperModel(model_dir, device="cpu", compute_type="int8", cpu_threads=threads)


def gpu_check() -> None:
    """Essai CUDA du lanceur (conteneur d'essai muni du GPU) : modèle base chargé sur le GPU et transcription de 2 s
    de son ; « cuda ok » sur la sortie standard, sinon code non nul et erreur sur la sortie d'erreur."""
    _env()
    import ctranslate2
    import numpy as np
    if ctranslate2.get_cuda_device_count() < 1:
        print("aucun GPU CUDA visible dans le conteneur ; si le GPU marchait avant, carte décrochée : « nvidia-smi » sur le worker, puis redémarrer ce serveur", file=sys.stderr)
        raise SystemExit(3)
    model = load_model("base", "cuda")
    t = np.arange(32000, dtype=np.float32) / 16000
    segments, _ = model.transcribe((0.1 * np.sin(2 * np.pi * 440 * t)).astype(np.float32), language="en",
                                   vad_filter=False, beam_size=1)
    list(segments)
    print("cuda ok", flush=True)


def main(work: str) -> None:
    _env()
    with open(os.path.join(work, "params.json"), encoding="utf-8") as f:
        p = json.load(f)
    started = time.monotonic()
    model = load_model(p.get("model") or "base", "cuda" if p.get("device") == "cuda" else "cpu", int(p.get("threads") or 2))
    rows, language, duration = [], None if p.get("language", "auto") == "auto" else p["language"], 0.0
    detected = None
    for offset, audio in audio_chunks(p["input"]):
        segments, info = model.transcribe(audio, language=language, vad_filter=bool(p.get("vad", True)), beam_size=5)
        before = len(rows)
        for seg in segments:
            rows.append({"start": offset + seg.start, "end": offset + seg.end, "text": seg.text})
            print(f"{offset + seg.end:.1f}", flush=True)         # avancement (secondes transcrites)
        detected = info.language if detected is None or len(rows) > before else detected
        if len(rows) > before:
            language = info.language                             # langue détectée au premier passage parlé, puis gardée
        duration = offset + len(audio) / RATE
    write_outputs(work, rows, language or detected, round(duration, 3), time.monotonic() - started)


WRAPPER = '''import sys, traceback
work = sys.argv[0].rsplit("/", 1)[0]
try:
    from mam.workflows.whisper_job import main
    main(work)
except Exception:
    with open(work + "/output.log", "a", encoding="utf-8") as f:
        f.write(traceback.format_exc()[-4000:])
    raise
'''
