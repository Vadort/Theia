"""Fichiers de livraison broadcast et cinéma (brique « Fichier maître ») : exécuté DANS le conteneur jetable du travail (sans
réseau, lecture seule), avec FFmpeg, raw2bmx (EBU), OpenJPEG et asdcplib intégrés à l'image media.
Lit params.json ({"steps": [...]}) préparé par mam.workflows.master_ops, écrit progress.json."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

FRAME_MB = 420                                  # mémoire d'un encodage JPEG 2000 en cours (image 2K brute, OpenJPEG)
MAX_TRIES = 6                                   # image trop lourde pour le profil : réencodée un peu plus compressée


class StepFailed(Exception):
    pass


def cpus() -> int:
    """Processeurs réellement accordés au conteneur (cgroup), bornés par sa mémoire."""
    n, mem = float(os.cpu_count() or 1), None
    try:
        quota, period = open("/sys/fs/cgroup/cpu.max").read().split()
        if quota != "max":
            n = min(n, int(quota) / int(period))
        limit = open("/sys/fs/cgroup/memory.max").read().strip()
        mem = None if limit == "max" else int(limit) / 1024 ** 2
    except (OSError, ValueError):
        pass
    return max(1, min(round(n), int(mem // FRAME_MB) if mem else 64))


def run(argv: list[str], cwd: str) -> None:
    proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, check=False)
    if proc.returncode != 0:
        text = (proc.stderr + proc.stdout).decode(errors="replace")
        lines = [ln for ln in text.splitlines() if "ERROR" in ln.upper() or "Warning" in ln] or text.splitlines()
        raise StepFailed(f"{os.path.basename(argv[0])} : {' '.join(' '.join(lines[-4:]).split())[-500:] or proc.returncode}")


class Progress:
    def __init__(self, work: str, total: int):
        self.path, self.total, self.done, self.last = os.path.join(work, "progress.json"), max(1, total), 0, 0.0

    def frame(self, n: int = 1) -> None:
        self.done += n
        if time.monotonic() - self.last > 2:
            self.last = time.monotonic()
            with open(self.path + ".tmp", "w") as f:
                json.dump({"done": self.done, "total": self.total}, f)
            os.replace(self.path + ".tmp", self.path)


def largest_part(path: str) -> int:
    """Plus grosse partie de tuile (une par composante en cinéma) d'une image JPEG 2000."""
    with open(path, "rb") as f:
        data = f.read()
    at, biggest = data.index(b"\xff\x90\x00\x0a"), 0
    while data[at:at + 2] == b"\xff\x90":
        size = int.from_bytes(data[at + 6:at + 10], "big") or len(data) - 2 - at
        biggest, at = max(biggest, size), at + size
    return biggest


def j2k(step: dict, work: str, progress: Progress) -> int:
    """Images brutes de FFmpeg → une image JPEG 2000 chacune, au profil exact (IMF ou cinéma) et sous la taille permise."""
    out = os.path.join(work, step["out"])
    os.makedirs(out, exist_ok=True)
    ff = subprocess.Popen(step["ffmpeg"], cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=open(os.path.join(work, "ffmpeg.log"), "wb"))
    ratio = [float(step["ratio"])]
    env = {**os.environ, "OPJ_NUM_THREADS": "1"}

    def encode(n: int, data: bytes) -> None:
        raw, dst = os.path.join(out, f"{n:07d}.rawl"), os.path.join(out, f"{n:07d}.j2k")
        with open(raw, "wb") as f:
            f.write(data)
        try:
            r = ratio[0]
            for _ in range(MAX_TRIES):
                p = subprocess.run(["opj_compress", "-i", raw, "-o", dst, "-F", step["raw"], *step["profile"], "-r", f"{r:.4f}"],
                                   capture_output=True, check=False, env=env)
                if p.returncode != 0 or not os.path.exists(dst):
                    raise StepFailed("opj_compress : " + " ".join(p.stderr.decode(errors="replace").split())[-300:])
                size = os.path.getsize(dst)
                if step.get("max_component"):
                    size = max(size, int(largest_part(dst) * step["max_bytes"] / step["max_component"]))
                if size <= step["max_bytes"]:
                    break
                r *= 1.01 * size / step["max_bytes"]
                ratio[0] = max(ratio[0], r)
            else:
                raise StepFailed("image impossible à ramener sous la taille permise par le profil")
            if step.get("rsiz"):
                with open(dst, "r+b") as f:
                    f.seek(6)                                       # SOC, SIZ, Lsiz, puis Rsiz (profil)
                    f.write(int(step["rsiz"]).to_bytes(2, "big"))
            os.replace(dst, os.path.join(out, f"{n:07d}.j2c"))
        finally:
            os.remove(raw)
    n, workers = 0, cpus()
    try:
        with ThreadPoolExecutor(workers) as pool:
            pending: set = set()
            while True:
                data = ff.stdout.read(step["frame_bytes"])
                if len(data) < step["frame_bytes"]:
                    break
                pending.add(pool.submit(encode, n, data))
                n += 1
                while len(pending) >= workers + 1:                   # mémoire bornée : une image d'avance
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for d in done:
                        d.result()
                        progress.frame()
            for d in pending:
                d.result()
                progress.frame()
    finally:
        ff.kill() if ff.poll() is None and sys.exc_info()[0] else None
        code = ff.wait()
    if code != 0 or not n:
        with open(os.path.join(work, "ffmpeg.log"), errors="replace") as f:
            raise StepFailed("ffmpeg : " + " ".join(f.read().split())[-400:])
    return n


def main(work: str) -> None:
    with open(os.path.join(work, "params.json"), encoding="utf-8") as f:
        p = json.load(f)
    progress = Progress(work, p.get("frames") or 0)
    result: dict = {}
    try:
        for step in p["steps"]:
            if step.get("mkdir"):
                os.makedirs(os.path.join(work, step["mkdir"]), exist_ok=True)
            if step["kind"] == "j2k":
                result["frames"] = j2k(step, work, progress)
                if result["frames"] != p["frames"]:
                    raise StepFailed(f"{result['frames']} images encodées sur {p['frames']} attendues")
            elif step["kind"] in ("imf", "dcp"):
                from mam.workflows import master_package
                getattr(master_package, step["kind"])(step, os.path.join(work, step["folder"]))
            else:
                run(step["argv"], work)
            for path in step.get("remove") or []:
                full = os.path.join(work, path)
                if os.path.isdir(full):
                    for name in os.listdir(full):
                        os.remove(os.path.join(full, name))
                    os.rmdir(full)
                elif os.path.exists(full):
                    os.remove(full)
    except StepFailed as exc:
        result = {"error": str(exc)}
    with open(os.path.join(work, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f)


WRAPPER = '''import sys, traceback
work = sys.argv[0].rsplit("/", 1)[0]
try:
    from mam.workflows.master_job import main
    main(work)
except Exception:
    with open(work + "/output.log", "a", encoding="utf-8") as f:
        f.write(traceback.format_exc()[-4000:])
    raise
'''
