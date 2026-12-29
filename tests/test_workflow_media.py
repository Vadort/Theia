"""Briques « Traitements » des workflows (lot 3) : travaux média confiés au service transcoder (faux FFmpeg et faux
stockage ici ; les arguments FFmpeg sont vérifiés à part, et sur un vrai FFmpeg quand il est installé)."""
import os
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from mam.models import (Asset, AssetStatus, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole, Storage,
                        WorkflowMediaJob, WorkflowRun, WorkflowStep)
from mam.workflows import engine, media
from tests.test_workflows import add_asset, drain, grant, graph_body, index, link, node, world  # noqa: F401


class MediaStorage:
    """Stockage objet en mémoire + originaux « storages/<id>/… » lus sur un dossier (montage simulé)."""

    def __init__(self, base, mount_root):
        self.base, self.mount_root = base, mount_root

    def _path(self, key):
        from mam.storages.files import parse_key
        p = parse_key(key)
        return None if p is None else os.path.join(self.mount_root, str(p[0]), p[1])

    def put(self, key, fileobj, content_type):
        self.base.put(key, fileobj, content_type)

    def download(self, key, fileobj):
        path = self._path(key)
        if path:
            with open(path, "rb") as f:
                fileobj.write(f.read())
            return
        from mam.storage import ObjectNotFound
        if key not in self.base.objects:
            raise ObjectNotFound(key)
        fileobj.write(self.base.objects[key][0])

    def open(self, key, byte_range=None):
        from mam.storage import StoredObject
        path = self._path(key)
        if path:
            data = open(path, "rb").read()
            return StoredObject(iter([data]), len(data), None, lambda: None)
        return self.base.open(key, byte_range)

    def copy(self, src, dst, on_progress=None):
        self.base.objects[dst] = self.base.objects[src]

    def delete(self, key):
        if not self._path(key):
            self.base.delete(key)


def fake_ffmpeg(args, timeout, **kw):
    """Écrit un fichier de sortie (dernier argument) ; « -f null » : rien."""
    if args[-1] != "-":
        with open(args[-1], "wb") as f:
            f.write(b"OUT:" + " ".join(args).encode()[:200])


def fake_probe(streams):
    def probe(path, timeout):
        return {"streams": streams, "format": {"format_name": "mov,mp4", "duration": "12.0"}}
    return probe


H264 = [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "r_frame_rate": "25/1"},
        {"codec_type": "audio", "codec_name": "aac"}]


@pytest.fixture
def media_world(world, ctx, tmp_path, monkeypatch):
    client, Session, h, ids = world
    _, base, _, _ = ctx
    storage = MediaStorage(base, str(tmp_path))
    monkeypatch.setattr("mam.storage.get_storage", lambda: storage)
    queued = []

    class Q:
        def enqueue(self, queue, kind, asset_id):
            queued.append((queue, kind, asset_id))
    monkeypatch.setattr("mam.queue.get_queue", lambda: Q())

    def runner(streams=H264):
        return media.MediaRunner(Session, storage, str(tmp_path), ffmpeg=fake_ffmpeg, probe=fake_probe(streams),
                                 require_mount=False)
    return client, Session, h, ids, storage, base, runner, queued, tmp_path


def work(Session, runner, rounds=10):
    """Moteur et service transcoder jusqu'à ce que plus rien ne bouge."""
    for _ in range(rounds):
        moved = drain(Session)
        while runner.run_once():
            moved += 1
        if not moved:
            return


def one_run(Session):
    with Session() as s:
        return s.scalars(select(WorkflowRun)).one()


def steps_of(Session, run_id):
    with Session() as s:
        return {st.node_id: st for st in s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == run_id))}


def add_storage(Session, ids, tmp_path, read_only=False, folder="prets"):
    with Session() as s:
        st = Storage(name=f"NAS {uuid.uuid4().hex[:4]}", protocol="smb", host="nas", share="media", read_only=read_only,
                     enabled=True, folder_id=ids[folder], access="rw", state="mounted")
        s.add(st)
        s.commit()
        os.makedirs(tmp_path / str(st.id), exist_ok=True)
        return st.id


# --- Options et arguments FFmpeg -----------------------------------------------------------------------------------

def test_transcode_options_compatibility_and_args():
    with pytest.raises(media.OptionError) as e:
        media.clean_transcode({"container": "webm", "video_codec": "h264"})
    assert "WebM" in e.value.errors["video_codec"]
    with pytest.raises(media.OptionError) as e:
        media.clean_transcode({"container": "mp4", "video_codec": "copy", "resolution": "720"})
    assert "Copier" in e.value.errors["video_codec"]
    with pytest.raises(media.OptionError):
        media.clean_transcode({"container": "mp4", "video_codec": "none", "audio_codec": "none"})
    wav = media.clean_transcode({"container": "wav"})
    assert wav["video_codec"] == "none" and wav["audio_codec"] == "pcm_s24le"
    args = media.transcode_args("/w/s", "/w/o.wav", wav)
    assert "-vn" in args and args[-3:] == ["-f", "wav", "/w/o.wav"]
    pr = media.clean_transcode({"container": "mov", "video_codec": "prores", "prores_profile": "4444", "audio_codec": "pcm_s24le"})
    a = media.transcode_args("/w/s", "/w/o.mov", pr)
    assert a[a.index("-profile:v") + 1] == "4" and "format=yuv444p10le" in a[a.index("-vf") + 1]
    h = media.clean_transcode({"container": "mp4", "video_codec": "h265", "rate_control": "bitrate", "video_bitrate": 5000,
                               "resolution": "custom", "width": 1280, "height": 536, "scale_mode": "fill", "fps": "29.97",
                               "loudness": "web", "trim_start": 5, "trim_duration": 10})
    a = media.transcode_args("/w/s", "/w/o.mp4", h)
    vf = a[a.index("-vf") + 1]
    assert "fps=30000/1001" in vf and "crop=1280:536" in vf and a[:2] == ["-ss", "5.000"]
    assert "-tag:v" in a and a[a.index("-b:v") + 1] == "5000k" and "loudnorm=I=-16:TP=-1:LRA=11" in a
    assert media.uses_nvenc(h, True) and not media.uses_nvenc({**h, "gpu": "off"}, True)
    assert not media.uses_nvenc(media.clean_transcode({"container": "mov", "video_codec": "h264", "pix_fmt": "yuv422p"}), True)
    assert media.expected_duration(h, 100) == 10 and media.expected_duration(h, 12) == 7
    with pytest.raises(media.OptionError) as e:                     # largeur impaire
        media.clean_transcode({"resolution": "custom", "width": 1279, "height": 720})
    assert "paires" in e.value.errors["width"]


def test_qc_evaluation_and_segments(tmp_path):
    opts = media.clean_qc({"video_codec": "h264", "resolution": "1080", "fps": "25", "min_duration": 10, "max_black": 1,
                           "max_silence": 2, "loudness": True})
    (tmp_path / "black_start.txt").write_text("frame:0 pts:0 pts_time:0\nlavfi.black_start=0\n")
    (tmp_path / "black_end.txt").write_text("frame:50 pts:50 pts_time:2\nlavfi.black_end=2\n")
    (tmp_path / "silence_start.txt").write_text("lavfi.silence_start=9.5\n")          # silence jusqu'à la fin
    (tmp_path / "r128.txt").write_text("lavfi.r128.I=-23.4\nlavfi.r128.true_peak=1.5\n")
    report = media.evaluate_qc({"streams": H264, "format": {"duration": "12"}}, opts, str(tmp_path))
    by = {c["key"]: c for c in report["checks"]}
    assert by["video_codec"]["ok"] and by["resolution"]["ok"] and by["fps"]["ok"] and by["min_duration"]["ok"]
    assert by["black"]["value"] == [(0.0, 2.0)] and not by["black"]["ok"]
    assert by["silence"]["value"] == [(9.5, 12.0)]
    assert by["loudness"]["ok"] and by["true_peak"]["ok"] is False and by["true_peak"]["value"] == 3.5
    assert report["passed"] is False and "Noirs" in report["failed"]
    args = media.qc_args("/w/s", "/w", opts, True, True)
    assert "blackdetect=d=1" in args[args.index("-filter_complex") + 1] and args[-2:] == ["null", "-"]
    assert media.qc_args("/w/s", "/w", media.clean_qc({}), True, True) is None


# --- Transcoder → Créer un asset → Déposer --------------------------------------------------------------------------

def _launch_media(media_world, nodes, links):
    client, Session, h, ids, storage, base, runner, _, _ = media_world
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, nodes, links))
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        key = s.get(Asset, a).storage_key
        base.objects[key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    work(Session, runner())
    run = one_run(Session)
    with Session() as s:
        jobs = s.scalars(select(WorkflowMediaJob).where(WorkflowMediaJob.run_id == run.id).order_by(WorkflowMediaJob.created_at)).all()
        return run, key, [j.params["source_key"] for j in jobs if j.kind == "transcode"]


def test_last_file_is_the_original_when_nothing_could_produce_one(media_world):
    """Constaté en production : « Transcoder » en tête, réglé sur « le dernier fichier produit », échouait."""
    run, original, sources = _launch_media(media_world, [
        node("m", "metadata.set", fields={"programme": "Journal"}), node("a", "media.transcode", container="mov", video_codec="prores", source="last"),
        node("w", "var.set", name="n", value="1"), node("b", "media.transcode", container="mp4", source="last")],
        [link("t", "m"), link("m", "a"), link("a", "w"), link("w", "b")])
    assert run.status == "succeeded", run.error
    assert sources[0] == original and sources[1].startswith(f"workflow/{run.id}/")      # la 2e prend bien le travail de la 1re


def test_last_file_still_fails_when_a_planned_treatment_was_skipped(media_world):
    """Traitement prévu avant mais sauté : l'original n'est pas pris à sa place sans le dire."""
    run, _, sources = _launch_media(media_world, [
        node("c", "flow.condition", conditions="{asset.title} = autre"), node("a", "media.transcode", container="mov", video_codec="prores"),
        node("b", "media.transcode", container="mp4", source="last")],
        [link("t", "c"), link("c", "a", "yes"), link("a", "b"), link("c", "b", "no")])
    assert run.status == "failed" and "aucun fichier média produit" in run.error and sources == []


def test_transcode_create_asset_switch_and_deposit(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    g = graph_body(ids, [
        node("tr", "media.transcode", container="mov", video_codec="prores", prores_profile="hq", audio_codec="pcm_s24le",
             filename="{asset.code}_HQ"),
        node("c", "asset.create", source="last", target="fixed", folder_id=str(ids["prets"]), title="{asset.title} (HQ)",
             switch=True),
        node("d", "media.deposit", source="last", storage_id=str(sid), subdir="livraisons", filename="",
             conflict="rename")],
        [link("t", "tr"), link("tr", "c"), link("c", "d")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    a = add_asset(Session, ids["rushes"])
    base.objects[f"o/x"] = (b"x", "video/mp4")
    with Session() as s:
        asset = s.get(Asset, a)
        base.objects[asset.storage_key] = (b"ORIGINAL", "video/mp4")
        code = asset.code
    index(Session, a)
    drain(Session)
    run = one_run(Session)
    st = steps_of(Session, run.id)["tr"]
    assert st.status == "running" and st.output["media_job"]                 # en action : travail confié au transcoder
    waiting = client.get(f"/workflow-runs/{run.id}", headers=h["alice"]).json()["steps"]
    assert [s["worker"] for s in waiting if s["node_id"] == "tr"] == [None]   # personne ne l'a encore pris
    monkeypatch.setenv("MAM_NODE", "worker-1")
    work(Session, runner())
    run = one_run(Session)
    assert run.status == "succeeded", run.error
    shown = {s["node_id"]: s["worker"] for s in client.get(f"/workflow-runs/{run.id}", headers=h["alice"]).json()["steps"]}
    assert shown["tr"] == shown["c"] == shown["d"] == "worker-1"
    steps = steps_of(Session, run.id)
    f = steps["tr"].output["file"]
    assert f["key"].startswith(f"workflow/{run.id}/") and f["ext"] == "mov" and f["name"] == f"{code}_HQ.mov"
    assert base.objects[f["key"]][0].startswith(b"OUT:")
    with Session() as s:
        new = s.get(Asset, uuid.UUID(steps["c"].output["new_asset_id"]))
        assert new.folder_id == ids["prets"] and new.title == "rush (HQ)" and new.status == AssetStatus.PENDING
        assert base.objects[new.storage_key][0] == base.objects[f["key"]][0]       # fichier recopié
        assert s.get(WorkflowRun, run.id).asset_id == new.id                     # le job continue sur le nouvel asset
    assert ("index", "index", str(new.id)) in queued
    out = steps["d"].output
    assert out["path"] == f"livraisons/{code}_HQ.mov" and (tmp / str(sid) / "livraisons" / f"{code}_HQ.mov").read_bytes().startswith(b"OUT:")
    assert not [p for p in os.listdir(tmp / str(sid) / "livraisons") if p.startswith(".theia")]


def test_deposit_conflict_fail_and_rights(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    ro = add_storage(Session, ids, tmp, read_only=True)
    secret = add_storage(Session, ids, tmp, folder="secret")
    for target in (ro, secret):
        g = graph_body(ids, [node("d", "media.deposit", source="original", storage_id=str(target))], [link("t", "d")])
        r = client.post("/workflows", headers=h["alice"], json=g)
        assert r.status_code == 422 and "stockage" in r.text
    opts = client.get("/workflows/options", headers=h["alice"]).json()
    assert [s["id"] for s in opts["deposit_storages"]] == [str(sid)]
    g = graph_body(ids, [node("d", "media.deposit", source="original", storage_id=str(sid), conflict="fail")], [link("t", "d")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIG", "video/mp4")
    (tmp / str(sid) / "rush.mp4").write_bytes(b"deja la")
    index(Session, a)
    work(Session, runner())
    run = one_run(Session)
    assert run.status == "failed" and "existe déjà" in run.error
    assert (tmp / str(sid) / "rush.mp4").read_bytes() == b"deja la"


# --- Contrôle qualité -----------------------------------------------------------------------------------------------

def test_qc_routes_pass_and_fail(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    g = graph_body(ids, [node("q", "media.qc", source="original", video_codec="h264", require_audio=True),
                         node("ok", "log", message="ok"), node("ko", "end", outcome="failure", message="QC KO")],
                   [link("t", "q"), link("q", "ok", "pass"), link("q", "ko", "fail")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    for title, streams in (("bon", H264), ("muet", H264[:1])):
        a = add_asset(Session, ids["rushes"], title=title)
        with Session() as s:
            base.objects[s.get(Asset, a).storage_key] = (b"ORIG", "video/mp4")
        index(Session, a)
        work(Session, runner(streams))
    with Session() as s:
        result = {s.get(Asset, r.asset_id).title: r for r in s.scalars(select(WorkflowRun))}
        assert result["bon"].status == "succeeded"
        assert result["muet"].status == "failed" and result["muet"].error == "QC KO"
        q = s.scalar(select(WorkflowStep).where(WorkflowStep.run_id == result["muet"].id, WorkflowStep.node_id == "q"))
        assert q.output["report"]["failed"] == ["Piste son"] and "Piste son" in q.output["message"]


# --- Copie physique, copie virtuelle, suppression d'un fichier partagé ----------------------------------------------

def test_physical_and_virtual_copies_share_safely(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    with Session() as s:
        grant(s, ids["alice"], "assets.delete")
        for fid in (ids["rushes"], ids["prets"]):
            s.scalars(select(FolderGrant).filter_by(folder_id=fid, user_id=ids["alice"])).one().role = FolderRole.MANAGER
        s.commit()
    g = graph_body(ids, [node("cp", "asset.copy", target="fixed", folder_id=str(ids["prets"]), title="{asset.title} copie"),
                         node("ln", "asset.link", target="fixed", folder_id=str(ids["prets"]), title="{asset.title} lien")],
                   [link("t", "cp"), link("cp", "ln")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        src = s.get(Asset, a)
        src.fields = {"programme": "JT"}
        src.media_metadata = {"detected_kind": "video"}
        src.duration_seconds = 12.0
        s.add(Derivative(asset_id=a, kind=DerivativeKind.PROXY, status=DerivativeStatus.READY, format="mp4",
                         storage_key=f"derivatives/{a}/proxy.mp4", size_bytes=5))
        s.commit()
        key = src.storage_key
    base.objects[key] = (b"ORIGINAL", "video/mp4")
    base.objects[f"derivatives/{a}/proxy.mp4"] = (b"PROXY", "video/mp4")
    index(Session, a)
    work(Session, runner())
    assert one_run(Session).status == "succeeded", one_run(Session).error
    with Session() as s:
        copies = {x.title: x for x in s.scalars(select(Asset).where(Asset.id != a))}
        cp, ln = copies["rush copie"], copies["rush lien"]
        assert cp.storage_key == f"originals/{cp.id}" and base.objects[cp.storage_key][0] == b"ORIGINAL"
        assert ln.storage_key == key and cp.status == ln.status == AssetStatus.INDEXED
        assert cp.fields == {"programme": "JT"} and ln.duration_seconds == 12.0
        for x in (cp, ln):
            d = s.scalar(select(Derivative).where(Derivative.asset_id == x.id))
            assert d.storage_key == f"derivatives/{x.id}/proxy.mp4" and base.objects[d.storage_key][0] == b"PROXY"
        ln_id = ln.id
    # Source supprimée (bouton Supprimer) : le fichier original reste, la copie virtuelle le désigne encore.
    assert client.delete(f"/assets/{a}", headers=h["alice"]).status_code == 204
    assert key in base.objects and f"derivatives/{a}/proxy.mp4" not in base.objects
    assert client.delete(f"/assets/{ln_id}", headers=h["alice"]).status_code == 204
    assert key not in base.objects                                                # dernier asset : fichier supprimé


# --- Supprimer : purge du fichier sur le stockage SMB/NFS -----------------------------------------------------------

def _nas_asset(Session, ids, sid, tmp, name):
    (tmp / str(sid) / "rushes").mkdir(parents=True, exist_ok=True)
    (tmp / str(sid) / "rushes" / name).write_bytes(b"NAS")
    with Session() as s:
        x = Asset(title=name, filename=name, mime_type="application/mxf", size_bytes=3, folder_id=ids["rushes"],
                  storage_key=f"storages/{sid}/rushes/{name}", storage_id=sid, location_path=f"rushes/{name}",
                  status=AssetStatus.PROCESSING)
        s.add(x)
        s.commit()
        return x.id


def test_delete_purges_network_file_only_when_writable(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    with Session() as s:
        grant(s, ids["alice"], "assets.delete")
        s.scalars(select(FolderGrant).filter_by(folder_id=ids["rushes"], user_id=ids["alice"])).one().role = FolderRole.MANAGER
        s.commit()
    g = graph_body(ids, [node("d", "asset.delete", mode="media")], [link("t", "d")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    rw, ro = add_storage(Session, ids, tmp), add_storage(Session, ids, tmp, read_only=True)
    a = _nas_asset(Session, ids, rw, tmp, "a.mxf")
    b = _nas_asset(Session, ids, ro, tmp, "b.mxf")
    index(Session, a)
    index(Session, b)
    work(Session, runner())
    with Session() as s:
        assert s.get(Asset, a) is None and not (tmp / str(rw) / "rushes" / "a.mxf").exists()
        assert s.get(Asset, b) is not None and (tmp / str(ro) / "rushes" / "b.mxf").exists()      # intact
        by = {r.asset_id: r for r in s.scalars(select(WorkflowRun))}
        assert by[b].status == "failed" and "lecture seule" in by[b].error
        ok = next(r for r in by.values() if r.status == "succeeded")
        d = s.scalar(select(WorkflowStep).where(WorkflowStep.run_id == ok.id))
        assert d.output["source_removed"] is True and d.output["source_path"].endswith("rushes/a.mxf")


def test_purge_failure_keeps_asset_and_retry_creates_new_job(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    with Session() as s:
        grant(s, ids["alice"], "assets.delete")
        s.scalars(select(FolderGrant).filter_by(folder_id=ids["rushes"], user_id=ids["alice"])).one().role = FolderRole.MANAGER
        s.commit()
    assert client.post("/workflows", headers=h["alice"],
                       json=graph_body(ids, [node("d", "asset.delete", mode="media")], [link("t", "d")])).status_code == 201
    rw = add_storage(Session, ids, tmp)
    a = _nas_asset(Session, ids, rw, tmp, "c.mxf")
    index(Session, a)
    r = runner()
    r._purge = lambda job_id, p: (_ for _ in ()).throw(media.JobFailed("suppression refusée par « NAS » (droits du partage)"))
    work(Session, r)
    run = one_run(Session)
    assert run.status == "failed" and "droits du partage" in run.error
    with Session() as s:
        assert s.get(Asset, a) is not None
        engine.retry_run(s, s.get(WorkflowRun, run.id))
        s.commit()
    work(Session, runner())
    with Session() as s:
        assert one_run(Session).status == "succeeded" and s.get(Asset, a) is None
        assert len(s.scalars(select(WorkflowMediaJob)).all()) == 2


# --- Annulation et nettoyage -----------------------------------------------------------------------------------------

def test_cancelled_run_cancels_pending_job_and_sweep_removes_old_files(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    g = graph_body(ids, [node("tr", "media.transcode", container="wav")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"O", "video/mp4")
    index(Session, a)
    drain(Session)
    run = one_run(Session)
    assert client.post(f"/workflow-runs/{run.id}/cancel", headers=h["alice"]).status_code == 200
    assert runner().run_once() is False
    with Session() as s:
        assert s.scalars(select(WorkflowMediaJob)).one().status == "cancelled"
    # Fichier de travail d'une exécution terminée depuis longtemps : supprimé ; pas celui d'un asset.
    with Session() as s:
        old = datetime.now(timezone.utc) - timedelta(days=30)
        r = s.get(WorkflowRun, run.id)
        r.finished_at = old
        j = s.scalars(select(WorkflowMediaJob)).one()
        j.params = {**j.params, "output_key": "workflow/x/old.wav"}
        s.commit()
    base.objects["workflow/x/old.wav"] = (b"W", "audio/wav")
    assert engine.sweep_work_files(Session, 7, storage=storage) == 1 and "workflow/x/old.wav" not in base.objects
    assert engine.sweep_work_files(Session, 7, storage=storage) == 0
    # Travail en attente dont l'exécution a été supprimée (workflow supprimé : run_id et step_id à NULL) : annulé.
    with Session() as s:
        j = s.scalars(select(WorkflowMediaJob)).one()
        j.status, j.run_id, j.step_id = "pending", None, None
        s.commit()
    assert runner().run_once() is False
    with Session() as s:
        assert s.scalars(select(WorkflowMediaJob)).one().status == "cancelled"


# --- Vrai FFmpeg (si installé) : transcodage et contrôle qualité réels -----------------------------------------------

def _ffmpeg_has(*encoders):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return all(f" {e} " in out for e in encoders)


@pytest.mark.skipif(not _ffmpeg_has("ffv1", "pcm_s24le", "prores_ks"), reason="FFmpeg avec ffv1, prores_ks et pcm_s24le requis")
def test_real_ffmpeg_transcode_and_qc(tmp_path):
    src = tmp_path / "src.mkv"
    # 4 s : 2 s de mire puis 2 s de noir ; son : 1 kHz puis silence.
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=2", "-f", "lavfi",
                    "-i", "color=black:s=320x240:r=25:d=2", "-f", "lavfi", "-i", "sine=f=1000:d=2:sample_rate=48000",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=2",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v];[2:a][3:a]concat=n=2:v=0:a=1[a]",
                    "-map", "[v]", "-map", "[a]", "-c:v", "ffv1", "-c:a", "pcm_s24le", "-t", "4", str(src)], check=True)

    class Mem:
        objects = {}

        def download(self, key, f):
            f.write(open(src, "rb").read())

        def put(self, key, f, mime):
            self.objects[key] = f.read()

    runner = media.MediaRunner(lambda: _NoDb(), Mem(), str(tmp_path), require_mount=False)
    runner._step = lambda *a, **k: None
    opts = {"container": "mov", "video_codec": "prores", "prores_profile": "lt", "audio_codec": "pcm_s24le",
            "resolution": "custom", "width": 640, "height": 360, "fps": "50", "loudness": "ebu_r128", "trim_start": 0.5}
    result = runner._transcode(uuid.uuid4(), {"source_key": "k", "duration": 4, "output_key": "workflow/r/o.mov",
                                              "filename": "o.mov", "options": opts})
    assert result["file"]["ext"] == "mov" and result["file"]["duration"] == pytest.approx(3.5, abs=0.1)
    report = runner._qc(uuid.uuid4(), {"source_key": "k", "options": {"max_black": 1, "max_silence": 1, "silence_db": -50,
                                                                       "loudness": True, "fps": "25", "min_duration": 3}})
    by = {c["key"]: c for c in report["checks"]}
    assert by["fps"]["ok"] and by["min_duration"]["ok"]
    assert not by["black"]["ok"] and by["black"]["value"][0][0] == pytest.approx(2.0, abs=0.1)
    assert not by["silence"]["ok"] and by["silence"]["value"][0][0] == pytest.approx(2.0, abs=0.2)
    assert by["loudness"]["value"] is not None and report["passed"] is False


class _NoDb:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def scalar(self, *a):
        return None


# --- Profils et choix dépendants du transcodage ; EBU R 103 dans le contrôle qualité --------------------------------

def test_transcode_profiles_are_valid_and_ui_fixture_matches_catalog():
    import json
    import pathlib
    from mam.workflows import bricks
    for key, (_, values) in media.PROFILES.items():
        assert media.clean_transcode({**values, "profile": key})["profile"] == key
    for c, codecs in media.VIDEO_BY_CONTAINER.items():          # chaque choix proposé est accepté par le serveur
        for v in codecs:
            for a in media.AUDIO_BY_CONTAINER[c]:
                if (v, a) == ("none", "none") or (media.CONTAINERS[c][4] and v != "none"):
                    continue
                try:
                    media.clean_transcode({"container": c, "video_codec": v, "audio_codec": a})
                except media.OptionError as exc:
                    assert set(exc.args[0]) <= {"video_codec", "audio_codec"}, (c, v, a, exc.args[0])
    with pytest.raises(media.OptionError) as exc:
        media.clean_transcode({"container": "webm", "video_codec": "vp9", "pix_fmt": "yuv422p10le", "audio_codec": "opus"})
    assert "pix_fmt" in exc.value.args[0]
    with pytest.raises(media.OptionError) as exc:
        media.clean_transcode({"container": "mp3", "video_codec": "none", "audio_codec": "mp3", "channels": "6"})
    assert "channels" in exc.value.args[0]
    fixture = pathlib.Path(__file__).parent / "ui" / "fixtures" / "transcode-brick.json"
    current = next(b for b in bricks.catalog() if b["key"] == "media.transcode")
    assert json.loads(fixture.read_text()) == json.loads(json.dumps(current)), \
        "brique modifiée : régénérer tests/ui/fixtures/transcode-brick.json"


def test_qc_r103_levels(tmp_path):
    opts = media.clean_qc({"gamut": True, "gamut_tolerance": 1, "gamut_sample": "sample"})
    args = media.qc_args("/w/s", "/w", opts, True, False)
    graph = args[args.index("-filter_complex") + 1]
    assert "separatefields" in graph and "/w/gamut.txt" in graph and args[:2] == ["-skip_frame:v", "nokey"]
    with_black = media.qc_args("/w/s", "/w", {**opts, "max_black": 2}, True, False)
    assert "-skip_frame:v" not in with_black                     # les noirs ont besoin de toutes les images
    (tmp_path / "gamut.txt").write_text("frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG=20\n"
                                        "frame:1 pts:1 pts_time:1\nlavfi.signalstats.YAVG=200\n")   # 0,5 % puis 4,9 %
    probe = {"streams": H264, "format": {"duration": "2"}}
    by = {c["key"]: c for c in media.evaluate_qc(probe, opts, str(tmp_path))["checks"]}
    assert by["gamut"]["ok"] is False and "1 trame(s) hors tolérance sur 2" in by["gamut"]["value"]
    loose = media.clean_qc({"gamut": True, "gamut_tolerance": 5})
    assert {c["key"]: c for c in media.evaluate_qc(probe, loose, str(tmp_path))["checks"]}["gamut"]["ok"]
    assert media.qc_args("/w/s", "/w", opts, False, True) is None   # pas de vidéo : rien à analyser


# --- Copie physique vers un stockage, Send to sans PAD, décocher un champ Oui / non --------------------------------

def test_physical_copy_to_writable_storage_creates_asset_on_storage(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)                                         # dossier « Prêts » : alice y dépose
    ro = add_storage(Session, ids, tmp, read_only=True)
    bad = graph_body(ids, [node("cp", "asset.copy", target="storage", storage_id=str(ro))], [link("t", "cp")])
    r = client.post("/workflows", headers=h["alice"], json=bad)
    assert r.status_code == 422 and "lecture et écriture" in r.text
    assert [s["id"] for s in client.get("/workflows/options", headers=h["alice"]).json()["copy_storages"]] == [str(sid)]
    g = graph_body(ids, [node("cp", "asset.copy", target="storage", storage_id=str(sid), subdir="copies/{asset.code}",
                              conflict="rename", title="{asset.title} NAS", switch=True),
                         node("m", "metadata.set", fields={"programme": "Sur le NAS"})],
                   [link("t", "cp"), link("cp", "m")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        src = s.get(Asset, a)
        src.media_metadata = {"detected_kind": "video"}
        src.size_bytes = 8
        s.add(Derivative(asset_id=a, kind=DerivativeKind.PROXY, status=DerivativeStatus.READY, format="mp4",
                         storage_key=f"derivatives/{a}/proxy.mp4", size_bytes=5))
        s.commit()
        key, code = src.storage_key, src.code
    base.objects[key] = (b"ORIGINAL", "video/mp4")
    base.objects[f"derivatives/{a}/proxy.mp4"] = (b"PROXY", "video/mp4")
    (tmp / str(sid) / "copies" / code).mkdir(parents=True)
    (tmp / str(sid) / "copies" / code / "rush.mp4").write_bytes(b"deja la")   # nom pris : « rush (2).mp4 »
    index(Session, a)
    work(Session, runner())
    run = one_run(Session)
    assert run.status == "succeeded", run.error
    with Session() as s:
        cp = s.scalar(select(Asset).where(Asset.title == "rush NAS"))
        rel = f"copies/{code}/rush (2).mp4"
        assert cp.storage_id == sid and cp.location_path == rel and cp.storage_key == f"storages/{sid}/{rel}"
        assert cp.folder_id == ids["prets"] and cp.status == AssetStatus.INDEXED and cp.size_bytes == 8
        assert cp.location_mtime == os.path.getmtime(tmp / str(sid) / rel)          # le scan le reconnaîtra tel quel
        assert cp.fields == {"programme": "Sur le NAS"}                             # job continué sur la copie
        d = s.scalar(select(Derivative).where(Derivative.asset_id == cp.id))
        assert base.objects[d.storage_key][0] == b"PROXY"
    assert (tmp / str(sid) / rel).read_bytes() == b"ORIGINAL"
    assert (tmp / str(sid) / "copies" / code / "rush.mp4").read_bytes() == b"deja la"


def test_send_to_without_pad_and_uncheck_bool(media_world):
    from mam.models import MetadataField, PLAYOUT_TAG, SendJob
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with Session() as s:
        s.get(Storage, sid).tags = [PLAYOUT_TAG]
        grant(s, ids["alice"], "assets.send")
        s.add(MetadataField(key="pad", label="PAD", type="bool", position=99))
        s.commit()
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, [node("r", "tags.remove", uncheck_field="programme")], [link("t", "r")]))
    assert r.status_code == 422 and "Oui / non" in r.text                          # pas un champ booléen
    g = graph_body(ids, [node("s1", "send.to", storage_id=str(sid)), node("s2", "send.to", storage_id=str(sid), pad=False,
                                                                        storage_subdir="sans-pad"),
                         node("r", "tags.remove", uncheck_field="pad")],
                   [link("t", "s1"), link("s1", "s2"), link("s2", "r")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        s.get(Asset, a).fields = {"pad": True, "tags": ["x"]}
        s.commit()
    index(Session, a)
    drain(Session)
    with Session() as s:
        jobs = {j.storage_subdir: j for j in s.scalars(select(SendJob))}
        assert jobs[None].kind == "pad" and jobs["sans-pad"].kind == "pivot"
        assert jobs["sans-pad"].detail.startswith("en attente : ")
        assert s.get(Asset, a).fields == {"pad": False, "tags": ["x"]}
        st = s.scalars(select(WorkflowStep).where(WorkflowStep.brick == "tags.remove")).one()
        assert st.output["unchecked"] == "pad" and "PAD" in st.output["message"]


def test_send_to_takes_the_last_produced_file(media_world):
    """« Fichier à envoyer » : le résultat des briques d'avant ; l'original sans fichier produit, ou si le réglage est absent."""
    from mam.models import PLAYOUT_TAG, SendJob
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with Session() as s:
        s.get(Storage, sid).tags = [PLAYOUT_TAG]
        grant(s, ids["alice"], "assets.send")
        s.commit()
    p = {"storage_id": str(sid)}
    bad = graph_body(ids, [node("s", "send.to", source="proxy", **p)], [link("t", "s")])
    assert client.post("/workflows", headers=h["alice"], json=bad).status_code == 422
    g = graph_body(ids, [node("s0", "send.to", source="last", storage_subdir="avant", **p), node("tr", "media.transcode", container="mp4"),
                         node("s1", "send.to", source="last", storage_subdir="apres", **p),
                         node("s2", "send.to", source="last", pad=False, storage_subdir="tel-quel", **p), node("s3", "send.to", storage_subdir="ancien", **p)],
                   [link("t", "s0"), link("s0", "tr"), link("tr", "s1"), link("s1", "s2"), link("s2", "s3")])
    r = client.post("/workflows", headers=h["alice"], json=g)
    assert r.status_code == 201, r.text
    assert {n["id"]: n["params"]["source"] for n in r.json()["graph"]["nodes"] if n["brick"] == "send.to"} == {
        "s0": "last", "s1": "last", "s2": "last", "s3": "original"}
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    work(Session, runner())
    with Session() as s:
        jobs = {j.storage_subdir: j for j in s.scalars(select(SendJob))}
        made = s.scalars(select(WorkflowStep).where(WorkflowStep.brick == "media.transcode")).one().output["file"]["key"]
        assert jobs["avant"].source_file is None and jobs["ancien"].source_file is None
        assert jobs["apres"].source_file["key"] == made and jobs["apres"].kind == "pad"
        assert jobs["tel-quel"].source_file["key"] == made and jobs["tel-quel"].filename.endswith(".mp4") and "tel quel" in jobs["tel-quel"].detail


def test_retention_covers_all_workflow_files_and_media_jobs(media_world, monkeypatch):
    """Même rétention que les autres jobs : fichiers de toutes les briques (rewrap, slate, transcription, sidecar)
    supprimés après JOBS_RETENTION_DAYS, puis lignes des travaux média purgées avec l'exécution ; jamais un fichier
    devenu l'original d'un asset."""
    from mam import retention
    from mam.config import Settings
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    monkeypatch.delenv("WORKFLOW_FILES_DAYS", raising=False)
    monkeypatch.setenv("JOBS_RETENTION_DAYS", "45")
    assert Settings().workflow_files_days == 45
    monkeypatch.setenv("WORKFLOW_FILES_DAYS", "10")
    assert Settings().workflow_files_days == 10
    g = graph_body(ids, [node("lg", "log", message="ok")], [link("t", "lg")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    now = datetime.now(timezone.utc)
    with Session() as s:
        s.get(Asset, a).storage_key = "workflow/r/devenu-original.mp4"
        run = s.get(WorkflowRun, one_run(Session).id)
        run.status, run.finished_at = "succeeded", now - timedelta(days=40)
        jobs = [WorkflowMediaJob(run_id=run.id, kind="op", status="done", params={"output_key": "workflow/r/slate.mov"},
                                 finished_at=now - timedelta(days=40)),
                WorkflowMediaJob(run_id=run.id, kind="transcribe", status="done", params={"output_prefix": "workflow/r/t"},
                                 result={"files": {"srt": {"key": "workflow/r/t.srt"}, "vtt": {"key": "workflow/r/t.vtt"}}},
                                 finished_at=now - timedelta(days=40)),
                WorkflowMediaJob(run_id=run.id, kind="deposit", status="done", params={"source_key": "workflow/r/side.json"},
                                 finished_at=now - timedelta(days=40)),
                WorkflowMediaJob(run_id=run.id, kind="transcode", status="done",
                                 params={"output_key": "workflow/r/devenu-original.mp4"}, finished_at=now - timedelta(days=40))]
        s.add_all(jobs)
        s.commit()
        run_id = run.id
    for k in ("slate.mov", "t.srt", "t.vtt", "side.json", "devenu-original.mp4"):
        base.objects[f"workflow/r/{k}"] = (b"x", "application/octet-stream")
    assert engine.sweep_work_files(Session, 45, storage=storage) == 0                # 40 j < 45 j : conservés
    assert engine.sweep_work_files(Session, 30, storage=storage) == 4
    assert sorted(k for k in base.objects if k.startswith("workflow/r/")) == ["workflow/r/devenu-original.mp4"]
    with Session() as s:
        done = retention.purge(s, 30)
        assert (done["workflow_runs"], done["workflow_media_jobs"]) == (1, 4)        # lignes purgées, fichiers nettoyés
        assert s.get(WorkflowRun, run_id) is None
        assert s.scalars(select(WorkflowMediaJob)).all() == []


def test_watchdog_recovers_stuck_job_logs_stack_and_ignores_late_result(media_world, monkeypatch, caplog):
    """Fil figé (réseau coupé pendant le travail, constaté en production) : le chien de garde, indépendant des fils,
    remet le travail en file, journalise la pile du fil bloqué et démarre un fil de remplacement ; le fil figé qui se
    réveille ensuite ne peut plus écrire son résultat."""
    import threading as th
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    g = graph_body(ids, [node("tr", "media.transcode", container="wav")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"O", "video/mp4")
    index(Session, a)
    drain(Session)
    release, entered = th.Event(), th.Event()

    def stuck_ffmpeg(args, timeout, **kw):
        entered.set()
        release.wait(10)
        return fake_ffmpeg(args, timeout, **kw)
    stuck = media.MediaRunner(Session, storage, str(tmp), ffmpeg=stuck_ffmpeg, probe=fake_probe(H264), require_mount=False)
    t = th.Thread(target=stuck.run_once, name="workflow-media-0")
    t.start()
    assert entered.wait(5)
    monkeypatch.setattr(media, "STALE_SECONDS", 0)
    spawned = []
    with caplog.at_level("ERROR", logger="mam.workflows.media"):
        assert media.MediaWatchdog(Session, spawned.append).check() == 1
    assert spawned == [1]
    rec = [r for r in caplog.records if getattr(r, "event", "") == "workflow_media_stuck"]
    assert rec and "stuck_ffmpeg" in rec[0].stack                        # pile du fil bloqué journalisée
    with Session() as s:
        j = s.scalars(select(WorkflowMediaJob)).one()
        assert j.status == "pending" and j.attempts == 1
    monkeypatch.setattr(media, "STALE_SECONDS", 180)
    assert runner().run_once() is True                                     # fil de remplacement : 2e tentative
    with Session() as s:
        j = s.scalars(select(WorkflowMediaJob)).one()
        assert (j.status, j.attempts) == ("done", 2)
        done_at = j.finished_at
    release.set()                                                          # le fil figé se réveille…
    t.join(5)
    with Session() as s:
        j = s.scalars(select(WorkflowMediaJob)).one()
        assert (j.status, j.attempts, j.finished_at) == ("done", 2, done_at)   # … sans écraser le résultat


def test_full_launcher_makes_the_job_wait_instead_of_failing(media_world, monkeypatch):
    """Lanceur plein (429 : grand conteneur de transcription compté 3 places, proxys d'ingest en direct) : le travail
    attend une place et réessaie ; la brique n'échoue plus « capacité atteinte » (test de charge à 4 conteneurs)."""
    from mam.transcoder.remote import LauncherBusy
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    monkeypatch.setattr(media.time, "sleep", lambda s: None)
    calls = []

    def busy_then_ok(args, timeout, **kw):
        calls.append(args)
        if len(calls) < 3:
            raise LauncherBusy("lanceur : capacité atteinte (4 conteneurs)")
        fake_ffmpeg(args, timeout, **kw)
    g = graph_body(ids, [node("tr", "media.transcode", container="mp4", video_codec="h264", audio_codec="aac")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    run = media.MediaRunner(Session, storage, str(tmp), ffmpeg=busy_then_ok, probe=fake_probe(H264), require_mount=False)
    work(Session, run)
    st = steps_of(Session, one_run(Session).id)["tr"]
    assert st.status == "succeeded", st.error
    assert len(calls) == 3


def test_launcher_full_for_too_long_fails_clearly(media_world, monkeypatch):
    from mam.transcoder.remote import LauncherBusy
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    monkeypatch.setattr(media.time, "sleep", lambda s: None)
    clock = [0.0]

    def always_busy(args, timeout, **kw):
        clock[0] += 600
        raise LauncherBusy("lanceur : capacité atteinte (4 conteneurs)")
    g = graph_body(ids, [node("tr", "media.transcode", container="mp4", video_codec="h264", audio_codec="aac")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    run = media.MediaRunner(Session, storage, str(tmp), ffmpeg=always_busy, probe=fake_probe(H264), require_mount=False,
                            clock=lambda: clock[0])
    work(Session, run)
    st = steps_of(Session, one_run(Session).id)["tr"]
    assert st.status == "failed" and "lanceur FFmpeg plein" in (st.error or "")


# --- Job qui attend un service : « en attente », pas « en action » ---------------------------------------------------

def test_step_waiting_for_the_transcoder_shows_as_waiting_then_running(media_world):
    from mam.models import WorkflowMediaJob
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    g = graph_body(ids, [node("tr", "media.transcode", container="mov", video_codec="prores", prores_profile="hq",
                              audio_codec="pcm_s24le")], [link("t", "tr")])
    wf = client.post("/workflows", headers=h["alice"], json=g).json()
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    run = one_run(Session)
    st = steps_of(Session, run.id)["tr"]
    assert st.status == "running" and st.output["waiting"] is True              # travail créé, service pas encore pris
    live = client.get(f"/workflows/{wf['id']}/live", headers=h["alice"]).json()
    assert live["nodes"]["tr"]["ready"] == 1 and live["nodes"]["tr"]["running"] == 0
    assert live["jobs"]["tr"][0]["status"] == "ready" and live["jobs"]["tr"][0]["detail"] == "en attente du service transcoder"
    assert client.get(f"/workflow-runs/{run.id}", headers=h["alice"]).json()["state"] == "waiting"
    with Session() as s:                                     # place FFmpeg attendue : toujours aucune action
        job = s.scalars(select(WorkflowMediaJob)).one()
        job.status, job.detail = "processing", "en attente d'une place FFmpeg (lanceur plein)"
        s.commit()
    drain(Session, now=datetime.now(timezone.utc) + timedelta(minutes=5))
    assert client.get(f"/workflows/{wf['id']}/live", headers=h["alice"]).json()["nodes"]["tr"]["ready"] == 1
    with Session() as s:                                     # le transcodage commence : « en action »
        job = s.scalars(select(WorkflowMediaJob)).one()
        job.detail, job.progress = "transcodage", 40
        s.commit()
    drain(Session, now=datetime.now(timezone.utc) + timedelta(minutes=10))
    live = client.get(f"/workflows/{wf['id']}/live", headers=h["alice"]).json()
    assert live["nodes"]["tr"]["running"] == 1 and live["nodes"]["tr"]["ready"] == 0
    assert live["jobs"]["tr"][0]["status"] == "running" and live["jobs"]["tr"][0]["progress"] == 40
    assert client.get(f"/workflow-runs/{run.id}", headers=h["alice"]).json()["state"] == "running"


def test_work_file_sweep_goes_through_every_batch_in_one_pass(media_world):
    """Jobs supprimés en masse (fin d'un test de charge, « Supprimer les jobs en échec ») : tous leurs fichiers partent
    au même passage, par lots, au lieu d'un lot toutes les 10 min."""
    from mam.models import WorkflowMediaJob
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    with Session() as s:
        for i in range(7):
            s.add(WorkflowMediaJob(kind="transcode", status="done", params={"output_key": f"workflow/gone/{i}.mp4"}))
            base.objects[f"workflow/gone/{i}.mp4"] = (b"W", "video/mp4")
        s.commit()
    assert engine.sweep_work_files(Session, 30, storage=storage, batch=3) == 7
    assert not [k for k in base.objects if k.startswith("workflow/gone/")]
    with Session() as s:
        assert all(j.cleaned for j in s.scalars(select(WorkflowMediaJob)))


def test_job_shows_running_again_as_soon_as_it_gets_its_ffmpeg_place():
    """Place FFmpeg obtenue (ou première progression après un lanceur plein) : le texte « en attente d'une place »
    est remplacé par celui de l'étape en cours, l'étape repasse « en action »."""
    from mam.workflows.media_bricks import job_waiting
    from types import SimpleNamespace
    details = []

    class Db:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, stmt):
            v = stmt.compile().params
            if "detail" in v:
                details.append(v["detail"])

        def commit(self):
            pass

    class Slots:
        def __init__(self):
            self.free = [None, None, "tok"]

        def try_acquire(self):
            return self.free.pop(0)

        def hold(self, token):
            from contextlib import nullcontext
            return nullcontext()

    runner = media.MediaRunner(lambda: Db(), None, "/tmp", require_mount=False, slots=Slots())
    jid = uuid.uuid4()
    runner._step(jid, "transcodage")
    with runner._slot(jid):
        assert details[-1] == "transcodage"
    assert details == ["transcodage", "en attente d'une place FFmpeg", "transcodage"]
    assert not job_waiting(SimpleNamespace(status="processing", detail=details[-1]))
    runner._step(jid, "en attente d'une place FFmpeg (lanceur plein)")       # lanceur plein, puis l'encodage avance
    runner._step(jid, progress=30)
    assert details[-1] == "transcodage"


def test_launcher_restart_makes_the_job_wait_without_using_its_attempts(media_world, monkeypatch):
    """Test de charge (2 h) : 8 jobs en échec « lanceur injoignable » pendant les secondes du redémarrage du lanceur
    (3 tentatives consommées aussitôt). Désormais : attente du lanceur, comme un lanceur plein, puis succès."""
    from mam.transcoder.remote import LauncherUnavailable
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    monkeypatch.setattr(media.time, "sleep", lambda s: None)
    calls = []

    def down_then_ok(args, timeout, **kw):
        calls.append(args)
        if len(calls) <= media.MAX_ATTEMPTS + 2:
            raise LauncherUnavailable("lanceur injoignable : [Errno 111] Connection refused")
        fake_ffmpeg(args, timeout, **kw)
    g = graph_body(ids, [node("tr", "media.transcode", container="mp4", video_codec="h264", audio_codec="aac")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    index(Session, a)
    run = media.MediaRunner(Session, storage, str(tmp), ffmpeg=down_then_ok, probe=fake_probe(H264), require_mount=False)
    work(Session, run)
    st = steps_of(Session, one_run(Session).id)["tr"]
    assert st.status == "succeeded", st.error
    with Session() as s:
        assert s.scalars(select(WorkflowMediaJob)).one().attempts == 1


def test_light_jobs_have_their_lane_and_oldest_run_goes_first(media_world):  # noqa: F811
    """Voie rapide : jamais un encodage ; file générale : l'exécution la plus ancienne d'abord."""
    from tests.test_workflows import body
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    wf = client.post("/workflows", headers=h["alice"], json=body(ids)).json()
    now, jobs = datetime.now(timezone.utc), {}
    with Session() as s:
        for name, age in (("ancienne", 60), ("récente", 5)):
            run = WorkflowRun(workflow_id=uuid.UUID(wf["id"]), workflow_version=1, trigger_key=name, triggered_by="manual",
                              graph={"nodes": [], "edges": []}, status="running", created_at=now - timedelta(minutes=age))
            s.add(run)
            s.flush()
            # Travaux de l'exécution récente créés avant ceux de l'ancienne : l'ordre d'arrivée ne décide pas.
            for kind in ("transcode", "copy", "archive"):
                job = WorkflowMediaJob(run_id=run.id, kind=kind, params={}, created_at=now - timedelta(seconds=60 - age))
                s.add(job)
                s.flush()
                jobs[job.id] = (name, kind)
        s.commit()
    r, done = runner(), []

    def process(job_id):
        done.append(jobs[job_id])
        with Session() as s:
            s.get(WorkflowMediaJob, job_id).status = "done"
            s.commit()
    r.process = process
    while r.run_once(media.LIGHT_KINDS):
        pass
    assert done == [("ancienne", "copy"), ("récente", "copy")]           # les encodages restent à la file générale
    # « Archiver » : sa propre voie, sans attendre les encodages ni retenir les petites copies
    while r.run_once(media.TRANSFER_KINDS):
        pass
    assert done[2:] == [("ancienne", "archive"), ("récente", "archive")]
    assert not set(media.LIGHT_KINDS) & set(media.TRANSFER_KINDS)
    while r.run_once():
        pass
    assert done[4:] == [("ancienne", "transcode"), ("récente", "transcode")]


def test_stopping_service_hands_its_jobs_over_at_once(media_world, monkeypatch):
    """Déploiement : les travaux en cours du transcoder arrêté restaient « en attente du lanceur FFmpeg (redémarrage) »
    3 min, pendant que d'autres prenaient leur place. Rendus à l'arrêt, ils sont repris aussitôt, sans être doublés."""
    from mam.models import WorkflowMediaJob
    _, Session, *_ = media_world
    monkeypatch.setattr(media, "_CLOSING", threading.Event())
    monkeypatch.setattr(media, "_ACTIVE", {})
    now = datetime.now(timezone.utc)
    with Session() as s:
        jobs = [WorkflowMediaJob(kind="qc", params={}, status="processing", attempts=n, heartbeat_at=now) for n in (1, 2, 1)]
        s.add_all(jobs)
        s.commit()
        mine, taken_over, other = (j.id for j in jobs)
    media._ACTIVE.update({mine: (1, 1), taken_over: (2, 1)})       # le 2e a été repris ailleurs ; le 3e est à un autre service
    assert media.hand_over(Session) == 1
    old = media.MediaRunner(Session, None, "/tmp", require_mount=False)
    old._step(mine, "en attente du lanceur FFmpeg (redémarrage)")     # le fil de l'ancien service n'écrit plus rien
    media._CURRENT.claim = (mine, 1)
    try:
        old._finish(mine, "failed", error="conteneur arrêté")
    finally:
        media._CURRENT.claim = None
    with Session() as s:
        assert [s.get(WorkflowMediaJob, i).status for i in (mine, taken_over, other)] == ["pending", "processing", "processing"]
        assert s.get(WorkflowMediaJob, mine).detail == "repris après le redémarrage du service"


def test_waiting_reason_follows_the_launcher(media_world, monkeypatch):
    """Lanceur redémarré puis plein : le motif affiché change, il ne reste pas sur « redémarrage »."""
    from mam.transcoder.remote import LauncherBusy, LauncherUnavailable
    _, Session, *_ = media_world
    monkeypatch.setattr(media.time, "sleep", lambda s: None)
    runner = media.MediaRunner(Session, None, "/tmp", require_mount=False)
    details, answers = [], [LauncherUnavailable("x"), LauncherUnavailable("x"), LauncherBusy("y"), LauncherBusy("y"), None]
    monkeypatch.setattr(runner, "_step", lambda job_id, detail=None, progress=None: detail and details.append(detail))

    def start():
        answer = answers.pop(0)
        if answer:
            raise answer
    runner._launch(uuid.uuid4(), start)
    assert details == ["en attente du lanceur FFmpeg (redémarrage)", "en attente d'une place FFmpeg (lanceur plein)"]


@pytest.mark.parametrize("how", ["annulé", "supprimé"])
def test_cancelled_job_stops_its_running_container(media_world, monkeypatch, how):
    """Constaté en production : jobs annulés, mais leurs contrôles qualité occupaient encore les 4 places FFmpeg. Le conteneur
    est arrêté aussitôt ; ni repli sur le processeur, ni nouvel essai, ni échec."""
    client, Session, h, ids, storage, base, _runner, queued, tmp = media_world
    monkeypatch.setattr(media, "ABANDON_SECONDS", 0.02)
    g = graph_body(ids, [node("tr", "media.transcode", container="mp4", video_codec="h264", audio_codec="aac")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"O", "video/mp4")
    index(Session, a)
    drain(Session)
    run, calls, killed = one_run(Session), [], threading.Event()
    # SQLite des tests : une seule connexion pour tous les fils. La lecture du fil de surveillance pouvait défaire
    # l'annulation en cours d'écriture (en service, chaque fil a sa connexion) : jamais en même temps.
    alone, look = threading.Lock(), media.MediaRunner._abandoned

    def abandoned(self, *a, **kw):
        with alone:
            return look(self, *a, **kw)
    monkeypatch.setattr(media.MediaRunner, "_abandoned", abandoned)

    class Launcher:
        def stopper(self):
            return killed.set

        def __call__(self, args, timeout, **kw):
            calls.append(args)
            with alone:
                assert client.post(f"/workflow-runs/{run.id}/cancel", headers=h["alice"]).status_code == 200
                if how == "supprimé":
                    assert client.delete(f"/workflow-runs/{run.id}", headers=h["alice"]).status_code == 204
            assert killed.wait(5), "conteneur jamais arrêté"
            from mam.transcoder.ffmpeg import FFmpegError
            raise FFmpegError("ffmpeg code 137")
    r = media.MediaRunner(Session, storage, str(tmp), ffmpeg=Launcher(), probe=fake_probe(H264), require_mount=False)
    assert r.run_once() is True and len(calls) == 1 and r.run_once() is False
    with Session() as s:
        job = s.scalars(select(WorkflowMediaJob)).one()
        assert (job.status, job.error) == ("cancelled", None)


def test_cancelling_a_run_drops_its_waiting_jobs_at_once(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    g = graph_body(ids, [node("tr", "media.transcode", container="wav")], [link("t", "tr")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    index(Session, add_asset(Session, ids["rushes"]))
    drain(Session)
    assert client.post(f"/workflow-runs/{one_run(Session).id}/cancel", headers=h["alice"]).status_code == 200
    with Session() as s:                                     # sans attendre qu'une place se libère
        assert s.scalars(select(WorkflowMediaJob)).one().status == "cancelled"


def _r103_runner(tmp_path, monkeypatch, calls, fail_gpu=False, available=True):
    """MediaRunner avec un GPU OpenCL simulé ; `calls` : [(moteur demandé, arguments)]."""
    from types import SimpleNamespace
    invalidated = []

    def ffmpeg(args, timeout, on_progress=None, duration=None, idle_timeout=None, gpu=False, **kw):
        calls.append((gpu, args))
        if fail_gpu and gpu == "opencl":
            raise RuntimeError("clBuildProgram failed")
        graph = args[args.index("-filter_complex") + 1]
        path = graph.split("signalstats.YAVG:file=")[1].split("[")[0]
        with open(path, "w") as f:
            f.write("frame:0 pts:0 pts_time:0\nlavfi.signalstats.YAVG=20\n")
    opencl = SimpleNamespace(status=lambda: SimpleNamespace(available=available), invalidate=invalidated.append)
    r = media.MediaRunner(None, None, str(tmp_path), ffmpeg=ffmpeg, require_mount=False, opencl=opencl,
                          probe=lambda p, *a, **k: {"streams": [dict(H264[0], width=1920, height=1080)], "format": {"duration": "60"}})
    monkeypatch.setattr(r, "_fetch", lambda *a, **k: open(a[2], "wb").close())
    monkeypatch.setattr(r, "_step", lambda *a, **k: None)
    monkeypatch.setattr(r, "_progress", lambda *a, **k: None)
    monkeypatch.setattr(r, "_launch", lambda job_id, run: run())
    return r, invalidated


R103 = {"source_key": "originals/x", "options": {"gamut": True, "gamut_tolerance": 1, "gamut_sample": "full"}}


def test_qc_gamut_runs_on_gpu_when_usable(tmp_path, monkeypatch):
    calls = []
    r, invalidated = _r103_runner(tmp_path, monkeypatch, calls)
    out = r._qc(uuid.uuid4(), R103)
    [(gpu, args)] = calls
    assert gpu == "opencl" and args[0] == "-init_hw_device" and "program_opencl" in args[args.index("-filter_complex") + 1]
    assert {c["key"]: c["ok"] for c in out["checks"]}["gamut"] and not invalidated


def test_qc_gamut_falls_back_to_cpu(tmp_path, monkeypatch):
    calls = []
    r, invalidated = _r103_runner(tmp_path, monkeypatch, calls, fail_gpu=True)
    out = r._qc(uuid.uuid4(), R103)
    assert [g for g, _ in calls] == ["opencl", False] and "program_opencl" not in " ".join(calls[1][1])
    assert {c["key"]: c["ok"] for c in out["checks"]}["gamut"] and "clBuildProgram" in invalidated[0]
    calls.clear()
    _r103_runner(tmp_path, monkeypatch, calls, available=False)[0]._qc(uuid.uuid4(), R103)
    assert [g for g, _ in calls] == [False]


def test_grouped_analyses_keep_gamut_on_gpu(tmp_path, monkeypatch):
    calls = []
    r, _ = _r103_runner(tmp_path, monkeypatch, calls)
    also = [{"node": "s", "kind": "scenes", "params": {"threshold": 0.4}}]
    out = r._analyses(uuid.uuid4(), "qc", {**R103, "also": also})
    [(gpu, args)] = calls
    assert gpu == "opencl" and args.count("-i") == 1 and args.index("-init_hw_device") < args.index("-i")
    assert out["also"] == {"s": {"scenes": []}}


def test_brick_on_proxy_waits_for_it_instead_of_failing(media_world):
    """Constaté au test de charge : file des proxys chargée, la brique « Marqueurs » échouait au bout de 3 essais."""
    from types import SimpleNamespace

    from mam.models import DerivativeKind, DerivativeStatus
    from mam.workflows.bricks import BrickError, Postpone
    from mam.workflows.media_bricks import source_file
    _, Session, _, ids, *_ = media_world
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        asset = s.get(Asset, a)
        asset.media_metadata = {"detected_kind": "video"}
        s.query(Derivative).filter_by(asset_id=a).delete()
        s.commit()
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        ctx = SimpleNamespace(db=s, asset=asset, now=now, output=None)
        with pytest.raises(Postpone) as wait:
            source_file(ctx, "proxy")
        assert wait.value.status == "running" and wait.value.output["waiting"] and "proxy" in wait.value.output["detail"]
        ctx.output, ctx.now = wait.value.output, now + timedelta(hours=13)
        with pytest.raises(BrickError, match="12 h"):
            source_file(ctx, "proxy")
        d = Derivative(asset_id=a, kind=DerivativeKind.PROXY, status=DerivativeStatus.FAILED, format="mp4", storage_key="d/x")
        s.add(d)
        s.commit()
        with pytest.raises(BrickError, match="échoué"):
            source_file(ctx, "proxy")
        d.status = DerivativeStatus.READY
        s.commit()
        assert source_file(ctx, "proxy")["key"] == "d/x"
        s.delete(d)
        asset.media_metadata = {"detected_kind": "audio"}
        s.commit()
        with pytest.raises(BrickError, match="choisissez l'original"):
            source_file(ctx, "proxy")


def test_intermediate_files_removed_one_day_after_success(media_world):
    client, Session, h, ids, storage, base, *_ = media_world
    g = graph_body(ids, [node("lg", "log", message="ok")], [link("t", "lg")])
    assert client.post("/workflows", headers=h["alice"], json=g).status_code == 201
    a = add_asset(Session, ids["rushes"])
    index(Session, a)
    drain(Session)
    now = datetime.now(timezone.utc)
    k = "workflow/r/{}".format

    def job(kind, out, src, **result):
        return WorkflowMediaJob(run_id=run_id, kind=kind, status="done", params={"output_key": k(out), "source_key": src},
                                result={"file": {"key": k(out), "ext": out.rsplit(".")[-1]}, **result})
    names = ("1.mp4", "2.mov", "final.mxf", "media.mp4", "t.srt")
    with Session() as s:
        run = s.get(WorkflowRun, one_run(Session).id)
        run_id, run.status, run.finished_at = run.id, "succeeded", now - timedelta(hours=2)
        s.get(Asset, a).storage_key = k("media.mp4")                    # devenu l'original d'un média
        s.add_all([job("transcode", "1.mp4", "originals/x"), job("op", "2.mov", k("1.mp4")), job("op", "final.mxf", k("2.mov")),
                   job("transcode", "media.mp4", "originals/x"), job("op", "final.mxf", k("media.mp4")), job("subtitles", "t.srt", k("t.srt"))])
        s.commit()
    for n in names:
        base.objects[k(n)] = (b"x", "video/mp4")
    left = lambda: sorted(n for n in names if k(n) in base.objects)     # noqa: E731
    assert engine.sweep_intermediates(Session, storage=storage) == 0                       # moins de 24 h
    with Session() as s:
        s.get(WorkflowRun, run_id).status = "failed"
        s.commit()
    assert engine.sweep_intermediates(Session, now + timedelta(days=1), storage) == 0      # en échec : relance possible
    with Session() as s:
        s.get(WorkflowRun, run_id).status = "succeeded"
        s.commit()
    assert engine.sweep_intermediates(Session, now + timedelta(days=1), storage) == 2
    assert left() == ["final.mxf", "media.mp4", "t.srt"]


def test_waiting_and_working_times_are_counted_apart(monkeypatch):
    """Lanceur plein puis place obtenue : l'attente n'est pas comptée comme du travail ; un échec compte aussi."""
    from mam.transcoder import remote
    clock = [100.0]
    monkeypatch.setattr(media.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(media.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + 10))
    r = media.MediaRunner(None, None, "/x", ffmpeg=lambda *a, **k: None, require_mount=False, clock=lambda: 0)
    monkeypatch.setattr(r, "_run_priority", lambda j: 0)
    monkeypatch.setattr(r, "_abandoned", lambda j: False)
    monkeypatch.setattr(r, "_step", lambda *a, **k: None)
    calls = []

    def fn(fail=False):
        calls.append(1)
        if len(calls) == 1:
            raise remote.LauncherBusy("plein")
        clock[0] += 1                                    # demande envoyée au lanceur
        remote._turn_started()
        clock[0] += 5
        if fail:
            raise ValueError("FFmpeg")
    media._CURRENT.times = times = {"wait": 0.0, "ffmpeg": 0.0}
    try:
        r._launch("j", fn)
        assert times == {"wait": 11.0, "ffmpeg": 5.0}
        with pytest.raises(ValueError):
            r._launch("j", lambda: fn(True))
        assert times == {"wait": 12.0, "ffmpeg": 10.0}
    finally:
        media._CURRENT.times = None
