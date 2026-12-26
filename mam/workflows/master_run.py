"""Travaux « Fichier maître » et « Assembler » sur le worker, et dépôt ou envoi d'un paquet de fichiers (IMF, DCP, OP-Atom Avid).

Un paquet est gardé entre deux briques dans une archive ZIP sans compression, puis déposé ou envoyé fichier par fichier."""
from __future__ import annotations

import json
import os
import posixpath
import shutil
import threading
import zipfile

from mam.workflows import assemble_ops as asm
from mam.workflows import master_job, master_ops

INDEXES = {"ASSETMAP.xml", "VOLINDEX.xml"}            # mêmes noms dans tous les paquets
MARGIN = 512 * 1024 ** 2


def _failed(text: str) -> Exception:
    from mam.workflows.media import JobFailed
    return JobFailed(text)


def _room(work: str, needed: int) -> None:
    free = shutil.disk_usage(work).free
    if free < needed + MARGIN:
        raise _failed(f"place insuffisante sur le disque de travail : {(needed + MARGIN) / 1024 ** 3:.1f} Go nécessaires, {free / 1024 ** 3:.1f} Go libres")


def _seconds(info: dict) -> float:
    try:
        return float((info.get("format") or {}).get("duration") or 0)
    except ValueError:
        return 0.0


# --- Fichier maître ------------------------------------------------------------------------------------------------------

def master(runner, job_id, p: dict) -> dict:
    from mam.workflows import media
    if runner.script_runner is None:
        raise _failed("fichier maître indisponible : il faut les conteneurs dédiés (FFMPEG_RUNNER=docker)")
    o = p["options"]
    label, family, package = master_ops.FORMATS[o["format"]]
    with runner.workspace() as work:
        name = f"{master_ops.SOURCE}.{p.get('source_ext') or 'bin'}"
        src = os.path.join(work, name)
        runner._fetch(job_id, p["source_key"], src, 0, 5)
        info = runner._probe(src)
        try:
            plan = master_ops.plan(o, info, name, _seconds(info))
        except master_ops.MasterError as exc:
            raise _failed(str(exc)) from None
        _room(work, master_ops.needed_bytes(o["format"], plan["frames"], plan["rate"], plan["tracks"]))
        clip = getattr(media._CURRENT, "clip", None)
        for step in plan["steps"]:
            for key in ("argv", "ffmpeg"):
                if clip and step.get(key) and step[key][0] == "ffmpeg":
                    step[key] = media.clip_inputs(step[key], clip)
        for file, text in plan["files"].items():
            with open(os.path.join(work, file), "w", encoding="utf-8") as f:
                f.write(master_ops.cube() if text == "cube" else text)
        with open(os.path.join(work, "wrapper.py"), "w", encoding="utf-8") as f:
            f.write(master_job.WRAPPER)
        with open(os.path.join(work, "params.json"), "w", encoding="utf-8") as f:
            json.dump({"steps": plan["steps"], "frames": plan["frames"]}, f)
        os.chmod(work, 0o777)
        heavy = any(s["kind"] == "j2k" for s in plan["steps"])
        runner._step(job_id, f"fabrication : {label}", 6)
        with _Watch(runner, job_id, work, plan["frames"]):
            _launch(runner, job_id, work, heavy)
        result = _result(work)
        if result.get("error"):
            raise _failed(f"{label} : {result['error']}")
        runner._step(job_id, "enregistrement du fichier produit", 93)
        stem = p["stem"]
        if package:
            made = os.path.join(work, plan["folder"])
            ext, mime, dst = "zip", "application/zip", os.path.join(work, "paquet.zip")
            files = pack(made, dst)
        else:
            dst = os.path.join(work, plan["file"])
            ext, mime, files = "mxf", "application/mxf", None
            if not os.path.isfile(dst):
                raise _failed(f"{label} : aucun fichier produit")
        size, duration = os.path.getsize(dst), plan["frames"] / plan["rate"]
        with open(dst, "rb") as f:
            runner._put(job_id, p["output_key"], f, mime, keep=None if package else dst)
    # Avid : fichiers directement dans le dossier choisi (« Avid MediaFiles/MXF/<n> » ne lit pas les sous-dossiers).
    folder = {"package": {"folder": None if family == "avid" else stem, "files": len(files)}} if package else {}
    return {"file": {"key": p["output_key"], "size": size, "ext": ext, "mime": mime, "duration": round(duration, 3), "name": f"{stem}.{ext}",
                     "label": label, **folder},
            "frames": plan["frames"], "rate": round(plan["rate"], 3), "interlaced": plan["interlaced"], "tracks": plan["tracks"], "files": files}


def _launch(runner, job_id, work: str, heavy: bool) -> None:
    try:
        runner._launch(job_id, lambda: runner.script_runner(work, runner.timeout, **({"size": "large"} if heavy else {})))
    except Exception as exc:
        from mam.transcoder.ffmpeg import FFmpegTimeout
        from mam.workflows.media import Abandoned
        if isinstance(exc, Abandoned):
            raise
        if isinstance(exc, FFmpegTimeout):
            raise _failed("fabrication trop longue : arrêtée (FFMPEG_MAX_JOB_SECONDS)") from None
        if "code 137" in str(exc):
            raise _failed("mémoire du conteneur épuisée (code 137)") from None
        if not os.path.exists(os.path.join(work, "result.json")):
            text = ""
            if os.path.exists(os.path.join(work, "output.log")):
                with open(os.path.join(work, "output.log"), encoding="utf-8", errors="replace") as f:
                    text = f.read()[-600:]
            raise _failed(f"fabrication en échec : {' '.join(str(exc).split())[:300]} {text}".strip()) from None


def _result(work: str) -> dict:
    try:
        with open(os.path.join(work, "result.json"), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        raise _failed("la fabrication n'a rendu aucun résultat (mémoire épuisée ?)") from None


class _Watch:
    """Avancement écrit par le conteneur (progress.json), repris dans la fiche du job."""

    def __init__(self, runner, job_id, work: str, frames: int):
        self.runner, self.job_id, self.path, self.stop, self.seen = runner, job_id, os.path.join(work, "progress.json"), threading.Event(), -1
        self.thread = threading.Thread(target=self._loop, name="workflow-master-progress", daemon=True)

    def _loop(self) -> None:
        while not self.stop.wait(5):
            try:
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
                if d["done"] != self.seen:
                    self.seen = d["done"]
                    self.runner._step(self.job_id, progress=6 + 84 * min(1, d["done"] / max(1, d["total"])))
            except (OSError, ValueError, KeyError):
                pass
            except Exception:                                 # base injoignable un instant : le travail continue
                pass

    def __enter__(self):
        self.thread.start()

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(5)


# --- Paquets de fichiers -------------------------------------------------------------------------------------------------

def pack(folder: str, dst: str) -> list[str]:
    """Archive ZIP sans compression ; chaque fichier est retiré une fois rangé (place disque). Index à la fin : un paquet dont
    la copie est interrompue n'est jamais pris pour complet."""
    names = sorted(os.listdir(folder), key=lambda n: (n in INDEXES, n.endswith(".xml"), n))
    if not names:
        raise _failed("aucun fichier produit")
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
        for name in names:
            z.write(os.path.join(folder, name), name)
            os.remove(os.path.join(folder, name))
    return names


def _members(z: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    out = [i for i in z.infolist() if not i.is_dir()]
    if any(i.filename != os.path.basename(i.filename) or i.filename.startswith(".") or "\\" in i.filename for i in out):
        raise _failed("paquet invalide : nom de fichier interdit")
    return out


def _place(folder: str | None, members, exists, conflict: str, where: str) -> str | None:
    """Dossier du paquet. Les noms de ses pistes sont uniques : leur présence veut dire que ce même paquet a commencé d'être
    copié (reprise après une coupure). Un index d'un AUTRE paquet : refus, ou autre dossier."""
    if folder is None or conflict == "overwrite":
        return folder
    own = [m.filename for m in members if m.filename not in INDEXES]
    for n in range(1, 1000):
        name = folder if n == 1 else f"{folder}_{n}"
        if not any(exists(name, i) for i in sorted(INDEXES)) or any(exists(name, x) for x in own):
            return name
        if conflict != "rename":
            raise _failed(f"un autre paquet « {folder} » existe déjà sur « {where} »")
    raise _failed("aucun nom de dossier libre")


def deposit(runner, job_id, p: dict) -> dict:
    """Paquet déposé fichier par fichier sur un stockage SMB/NFS."""
    name, sid, base, directory = runner._deposit_dir(p)
    with runner.workspace() as work:
        src = os.path.join(work, "paquet.zip")
        _room(work, int(p.get("size") or 0))
        runner._step(job_id, "lecture du paquet", 0)
        with open(src, "wb") as f:
            runner._get(job_id, p["source_key"], f)
        with zipfile.ZipFile(src) as z:
            members = _members(z)
            folder = _place(p["package"].get("folder"), members, lambda d, n: os.path.exists(os.path.join(directory, d, n)), p.get("conflict", "fail"), name)
            target = os.path.join(directory, folder) if folder else directory
            os.makedirs(target, exist_ok=True)
            total, done = sum(m.file_size for m in members) or 1, 0
            for m in members:
                final, tmp = os.path.join(target, m.filename), os.path.join(target, f".{job_id}.tmp")
                rel = os.path.relpath(final, base)
                if m.filename not in INDEXES and os.path.exists(final) and os.path.getsize(final) == m.file_size:
                    done += m.file_size                           # déjà copié avant une coupure
                    continue
                runner._step(job_id, f"copie vers « {name} » : {m.filename}", 5 + 93 * done / total)
                try:
                    with z.open(m) as r, open(tmp, "wb") as w:
                        beat = runner._beat(job_id)
                        while data := r.read(4 * 1024 ** 2):
                            w.write(data)
                            beat()
                        w.flush()
                        os.fsync(w.fileno())
                    runner._register_companion(job_id, sid, rel, bool(p.get("companion")))
                    os.replace(tmp, final)
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                runner._companion_written(sid, rel, m.file_size, os.path.getmtime(final))
                done += m.file_size
    return {"storage": name, "path": os.path.relpath(target, base) if folder or p.get("subdir") else name, "size": total, "count": len(members)}


def deliver(runner, job_id, p: dict, remote, path: str, target: dict) -> dict:
    """Paquet envoyé fichier par fichier vers une destination distante. `path` : chemin prévu, nom de l'archive compris."""
    parent = posixpath.dirname(path)
    conflict = p.get("conflict", "fail")
    with runner.workspace() as work:
        src = os.path.join(work, "paquet.zip")
        _room(work, int(p.get("size") or 0))
        runner._step(job_id, "lecture du paquet", 0)
        with open(src, "wb") as f:
            runner._get(job_id, p["source_key"], f)
        with zipfile.ZipFile(src) as z:
            members = _members(z)
            wanted = os.path.splitext(posixpath.basename(path))[0] if p["package"].get("folder") else None
            folder = _place(wanted, members, lambda d, n: remote.exists(posixpath.join(parent, d, n)), conflict, target["name"])
            place = posixpath.join(parent, folder) if folder else parent
            total, done = sum(m.file_size for m in members) or 1, 0
            for m in members:
                full = posixpath.join(place, m.filename)
                if m.filename not in INDEXES and remote.exists(full) and remote.size(full) == m.file_size:
                    done += m.file_size
                    continue
                runner._step(job_id, f"envoi vers « {target['name']} » : {m.filename}", 5 + 93 * done / total)
                beat = runner._beat(job_id)
                with z.open(m) as r:
                    remote.put(r, full, m.file_size, "overwrite" if remote.lists else conflict, beat)
                done += m.file_size
    return {"target": target["name"], "path": place or "/", "size": total}


# --- Assembler -----------------------------------------------------------------------------------------------------------

def assemble(runner, job_id, p: dict) -> dict:
    """Plans encodés un à un dans le format final, puis mis bout à bout sans réencodage ; son encodé une seule fois."""
    o, clips = p["options"], p["clips"]
    label, ext, mime = asm.FORMATS[o["format"]][:3]
    segment = asm.FORMATS[o["format"]][5]
    with runner.workspace() as work:
        t, videos, sounds, total, position, warnings = None, [], [], 0, None, list(p.get("notes") or [])
        path = lambda n: os.path.join(work, n)                                                                      # noqa: E731

        def add(args_of, frames: int, lo: float, hi: float) -> None:
            nonlocal total
            k = len(videos)
            v, a = f"plan{k:03d}.{segment}", f"plan{k:03d}.wav"
            runner._ff(job_id, args_of(path(v), path(a)), frames / float(t["rate"]), lo, hi)
            videos.append(v)
            sounds.append(a)
            total += frames
        for k, c in enumerate(clips):
            lo, hi = 90 * k / len(clips), 90 * (k + 1) / len(clips)
            src = path(f"media{k:03d}.{c.get('ext') or 'bin'}")
            same = next((j for j in range(k) if clips[j]["key"] == c["key"]), None)
            if same is not None:
                src = path(f"media{same:03d}.{c.get('ext') or 'bin'}")
            if not os.path.exists(src):
                _room(work, int(c.get("size") or 0))
                runner._fetch(job_id, c["key"], src, lo, lo + (hi - lo) * .1)
            info = runner._probe(src)
            seconds = _seconds(info)
            try:
                t = t or asm.target(o, info)
                r = t["rate"]
                if c.get("event"):
                    start, length = asm.cut(c["event"], info, seconds, bool(p.get("drop")), c["label"])
                    base = round(r)
                    rec_in, rec_out = (asm.tc_frames(c["event"][x], base, bool(p.get("drop"))) for x in ("rec_in", "rec_out"))
                    if position is not None and rec_in > position:          # trou dans l'EDL : noir
                        hole = rec_in - position
                        runner._step(job_id, f"noir avant l'événement {c['event']['number']}", lo)
                        add(lambda v, a: asm.black_args(o, t, hole, v, a, runner.threads), hole, lo, lo)
                    elif position is not None and rec_in < position:
                        raise asm.AssembleError(f"événement {c['event']['number']} : recouvre le plan précédent (une seule piste image)")
                    # Longueur de l'EDL à la cadence du montage : l'arrondi d'un plan ne décale pas les suivants.
                    frames, position = rec_out - rec_in, rec_out
                    info = {**info, "format": {**(info.get("format") or {}), "duration": f"{length:.6f}"}}
                    if abs(length - frames / float(r)) > .5:
                        raise asm.AssembleError(f"événement {c['event']['number']} : longueurs source et montage différentes (vitesse modifiée ?) ; "
                                                "vérifiez la cadence du montage")
                else:
                    start = 0.0
                    frames = master_ops.frame_count(info, r, seconds)
                    if k and o.get("gap"):
                        hole = round(o["gap"] * float(r))
                        add(lambda v, a: asm.black_args(o, t, hole, v, a, runner.threads), hole, lo, lo)
                runner._step(job_id, f"plan {k + 1} sur {len(clips)} : {c['label']}", lo)
                add(lambda v, a: asm.segment_args(o, t, src, info, frames, start, v, a, runner.threads), frames, lo + (hi - lo) * .1, hi)
            except (asm.AssembleError, master_ops.MasterError) as exc:
                raise _failed(f"« {c['label']} » : {exc}" if c["label"] not in str(exc) else str(exc)) from None
            if not any(x["key"] == c["key"] for x in clips[k + 1:]):
                os.remove(src)
        for name, items in (("images.ffconcat", videos), ("sons.ffconcat", sounds)):
            with open(path(name), "w", encoding="utf-8") as f:
                f.write("ffconcat version 1.0\n" + "".join(f"file {x}\n" for x in items))
        runner._step(job_id, "assemblage des plans", 91)
        dst = path(f"montage.{ext}")
        runner._ff(job_id, asm.final_args(o, t, path("images.ffconcat"), path("sons.ffconcat"), dst, p.get("tc") or "10:00:00:00"),
                   total / float(t["rate"]), 91, 95)
        got = _seconds(runner._probe(dst))
        if abs(got - total / float(t["rate"])) > 0.1:
            raise _failed(f"montage incomplet : {got:.2f} s au lieu de {total / float(t['rate']):.2f} s")
        size = os.path.getsize(dst)
        runner._step(job_id, "enregistrement du fichier produit", 96)
        with open(dst, "rb") as f:
            runner._put(job_id, p["output_key"], f, mime, keep=dst)
    return {"file": {"key": p["output_key"], "size": size, "ext": ext, "mime": mime, "duration": round(got, 3), "name": p["filename"], "label": label},
            "clips": len(clips), "frames": total, "rate": round(float(t["rate"]), 3), "width": t["width"], "height": t["height"], "warnings": warnings}
