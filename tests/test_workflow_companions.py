"""Fichiers annexes des workflows : à côté de l'original (Déposer, Écrire un fichier compagnon), sous-titres d'un
Send to, jamais indexés par le scan du stockage, jamais à la place d'un média."""
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from mam.models import (PLAYOUT_TAG, Asset, AssetAttachment, Derivative, DerivativeKind, DerivativeStatus, FolderGrant, FolderRole,
                        SendJob, Storage, StorageCompanionFile, StoragePendingFile)
from mam.transcoder.nvenc import NvencDetector, NvencStatus
from mam.workflows import engine, media, whisper_job
from tests.test_storage_watch import STABLE, assets, run_due, watch
from tests.test_storages import scan_env  # noqa: F401
from tests.test_workflow_media import (H264, _nas_asset, add_storage, fake_ffmpeg, fake_probe, media_world, one_run,  # noqa: F401
                                       steps_of, work)
from tests.test_workflows import add_asset, grant, graph_body, index, link, node, world  # noqa: F401


def whisper_runner(Session, storage, tmp):
    def container(work_dir, timeout, **options):
        whisper_job.write_outputs(work_dir, [{"start": 0, "end": 2, "text": "Bonjour"}], "fr", 2.0, 1.0)
    return media.MediaRunner(Session, storage, str(tmp), ffmpeg=fake_ffmpeg, probe=fake_probe(H264), require_mount=False,
                             script_runner=container,
                             whisper_gpu=NvencDetector(lambda: NvencStatus(True, "ok", 0.0), name="Whisper CUDA"))


def nas(media_world, name="Film [VF].mxf", **kw):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp, **kw)
    return sid, _nas_asset(Session, ids, sid, tmp, name), tmp / str(sid) / "rushes"


def launch(media_world, nodes, asset_id):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    edges = [link(a, b) for a, b in zip(["t"] + [n["id"] for n in nodes], [n["id"] for n in nodes])]
    r = client.post("/workflows", headers=h["alice"], json=graph_body(ids, nodes, edges))
    assert r.status_code == 201, r.text
    index(Session, asset_id)
    work(Session, whisper_runner(Session, storage, tmp))
    run = one_run(Session)
    return run, steps_of(Session, run.id)


def test_transcripts_beside_original_with_its_exact_name(media_world):
    Session = media_world[1]
    sid, a, d = nas(media_world)
    run, steps = launch(media_world, [node("tr", "media.transcribe", language="fr"),
                                      node("d", "media.deposit", source="transcripts", place="beside")], a)
    assert run.status == "succeeded", run.error
    assert sorted(os.listdir(d)) == ["Film [VF].mxf", "Film [VF].srt", "Film [VF].txt", "Film [VF].vtt"]
    assert (d / "Film [VF].mxf").read_bytes() == b"NAS" and "Bonjour" in (d / "Film [VF].srt").read_text()
    assert steps["d"].output["path"] == "rushes/Film [VF].srt" and len(steps["d"].output["paths"]) == 3
    with Session() as s:
        assert {c.path for c in s.scalars(select(StorageCompanionFile))} == {f"rushes/Film [VF].{x}" for x in ("srt", "vtt", "txt")}


def test_one_name_taken_writes_nothing(media_world):
    sid, a, d = nas(media_world, "film.mxf")
    (d / "film.vtt").write_text("à moi")
    run, _ = launch(media_world, [node("tr", "media.transcribe", language="fr"),
                                  node("d", "media.deposit", source="transcripts", place="beside")], a)
    assert run.status == "failed" and "existe déjà" in run.error
    assert sorted(os.listdir(d)) == ["film.mxf", "film.vtt"] and (d / "film.vtt").read_text() == "à moi"


@pytest.mark.parametrize("conflict,ok", [("overwrite", False), ("fail", False), ("rename", True)])
def test_original_is_never_replaced(media_world, conflict, ok):
    sid, a, d = nas(media_world, "film.mp4")
    media_world[5].objects["x"] = (b"", "")
    run, _ = launch(media_world, [node("tr", "media.transcode", container="mp4", video_codec="h264"),
                                  node("d", "media.deposit", source="last", place="beside", conflict=conflict)], a)
    assert (run.status == "succeeded") is ok, run.error
    assert (d / "film.mp4").read_bytes() == b"NAS"
    assert sorted(os.listdir(d)) == (["film (2).mp4", "film.mp4"] if ok else ["film.mp4"])


def test_read_only_storage_refused_and_original_source_rejected(media_world):
    client, Session, h, ids = media_world[:4]
    sid, a, d = nas(media_world, "film.mxf", read_only=True)
    r = client.post("/workflows", headers=h["alice"],
                    json=graph_body(ids, [node("d", "media.deposit", source="original", place="beside")], [link("t", "d")]))
    assert r.status_code == 422
    run, _ = launch(media_world, [node("w", "metadata.write", format="both")], a)
    assert run.status == "failed" and "lecture seule" in run.error and os.listdir(d) == ["film.mxf"]


def test_owner_without_deposit_right_writes_nothing(media_world):
    sid, a, d = nas(media_world, "film.mxf", folder="secret")
    run, _ = launch(media_world, [node("w", "metadata.write")], a)
    assert run.status == "failed" and "droit de déposer" in run.error and os.listdir(d) == ["film.mxf"]


def test_write_sidecar_both_formats_then_cleanup(media_world):
    client, Session, h, ids, storage, base, *_ = media_world
    sid, a, d = nas(media_world, "film.mxf")
    run, steps = launch(media_world, [node("w", "metadata.write", format="both")], a)
    assert run.status == "succeeded", run.error
    assert sorted(os.listdir(d)) == ["film.json", "film.mxf", "film.xml"]
    assert json.loads((d / "film.json").read_text())["media"]["title"] == "film.mxf"
    assert len([k for k in base.objects if k.startswith("workflow/")]) == 2
    engine.sweep_work_files(Session, 30, now=datetime.now(timezone.utc) + timedelta(days=40), storage=storage)
    assert not [k for k in base.objects if k.startswith("workflow/")] and (d / "film.xml").exists()


def test_original_in_theia_storage_gets_an_attachment(media_world):
    client, Session, h, ids, storage, base, *_ = media_world
    a = add_asset(Session, ids["rushes"])
    run, steps = launch(media_world, [node("w", "metadata.write", conflict="overwrite")], a)
    assert run.status == "succeeded", run.error
    with Session() as s:
        att = s.scalars(select(AssetAttachment)).one()
        assert att.asset_id == a and att.name == "rush.xml" and base.objects[att.storage_key][0].startswith(b"<?xml")
        old = att.storage_key
    r = client.post(f"/workflows/{run.workflow_id}/runs", headers=h["alice"], json={"asset_id": str(a)})
    assert r.status_code < 300, r.text
    work(Session, whisper_runner(Session, storage, media_world[8]))          # l'ancienne pièce jointe est remplacée
    with Session() as s:
        assert s.scalars(select(AssetAttachment)).one().storage_key != old and old not in base.objects


def test_resumed_deposit_recognises_its_own_file(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    base.objects["workflow/x/a.srt"] = (b"1234", "text/plain")
    job, other = uuid.uuid4(), uuid.uuid4()
    p = {"storage_id": str(sid), "source_key": "workflow/x/a.srt", "size": 4, "filename": "a.srt", "conflict": "fail", "companion": True}
    r = runner()
    assert r._deposit(job, p)["path"] == "a.srt" and r._deposit(job, p)["path"] == "a.srt"
    with pytest.raises(media.JobFailed):
        r._deposit(other, p)


@pytest.mark.parametrize("wanted,names", [("srt", ["Sujet.srt"]), ("all", ["Sujet.srt", "Sujet.txt", "Sujet.vtt"])])
def test_send_to_takes_the_subtitles(media_world, wanted, names):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with Session() as s:
        s.get(Storage, sid).tags = [PLAYOUT_TAG]
        grant(s, ids["alice"], "assets.send")
        s.commit()
    a = add_asset(Session, ids["rushes"], title="Sujet")
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"O", "video/mp4")
    run, steps = launch(media_world, [node("tr", "media.transcribe", language="fr"),
                                      node("s", "send.to", storage_id=str(sid), subtitles=wanted)], a)
    assert run.status == "succeeded", run.error
    assert sorted(os.listdir(tmp / str(sid))) == names and sorted(steps["s"].output["subtitle_names"]) == names


def test_send_to_without_subtitles_sends_nothing(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    with Session() as s:
        s.get(Storage, sid).tags = [PLAYOUT_TAG]
        grant(s, ids["alice"], "assets.send")
        s.commit()
    run, _ = launch(media_world, [node("s", "send.to", storage_id=str(sid), subtitles="srt")], add_asset(Session, ids["rushes"]))
    assert run.status == "failed" and "sous-titre" in run.error
    with Session() as s:
        assert s.scalars(select(SendJob)).all() == []


def test_scan_ignores_companions_and_forgets_deleted_ones(scan_env):
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("film.mxf")
    put("film_proxy.mp4")
    with Session() as s:
        s.add(StorageCompanionFile(storage_id=sid, path="film_proxy.mp4", written_at=datetime.now(timezone.utc) - timedelta(days=1)))
        s.commit()
    watch(Session, sid)
    run_due(sc)
    sc.advance(STABLE + 1)
    run_due(sc)
    assert set(assets(Session, sid)) == {"film.mxf"}
    # Vu par un scan commencé avant l'écriture : retiré des fichiers en attente.
    put("tard.mp4")
    sc.advance(200)
    sc.schedule_due()
    sc.run_pending()
    with Session() as s:
        assert s.scalars(select(StoragePendingFile.path)).all() == ["tard.mp4"]
        s.add(StorageCompanionFile(storage_id=sid, path="tard.mp4", written_at=datetime.now(timezone.utc)))
        s.commit()
    sc.advance(STABLE + 1)
    assert sc.confirm_pending() == 0 and set(assets(Session, sid)) == {"film.mxf"}
    os.remove(d / "film_proxy.mp4")
    scan()
    with Session() as s:
        assert s.scalars(select(StorageCompanionFile.path)).all() == ["tard.mp4"]


# --- Arborescence et suppression d'un média ---------------------------------------------------------------------------

def test_files_tree_lists_every_file_with_its_path(media_world):
    client, Session, h, ids, storage, base, *_ = media_world
    sid, a, d = nas(media_world, "film.mxf")
    with Session() as s:
        for kind, key in (("thumbnail", "derivatives/x/t.jpg"), ("proxy", "derivatives/x/p.mp4"), ("waveform", "derivatives/x/w.json")):
            s.add(Derivative(asset_id=a, kind=DerivativeKind(kind), status=DerivativeStatus.READY, format="x", storage_key=key))
        s.commit()
    run, _ = launch(media_world, [node("tr", "media.transcribe", language="fr"),
                                  node("d", "media.deposit", source="last", place="beside"),
                                  node("r", "report.create", format="pdf")], a)
    assert run.status == "succeeded", run.error
    r = client.get(f"/assets/{a}/files", headers=h["alice"])
    assert r.status_code == 200, r.text
    files = r.json()
    by = {f["id"]: f for f in files}
    assert files[0]["id"] == "original" and files[0]["path"] == "rushes/film.mxf" and files[0]["storage"].startswith("NAS")
    assert by["waveform"]["parent"] == "proxy" and by["proxy"]["path"].endswith("/derivatives/x/p.mp4")
    beside = [f for f in files if f["kind"] == "companion"]
    assert [f["path"] for f in beside] == ["rushes/film.srt"] and beside[0]["size_bytes"] > 0
    work_files = [f for f in files if f["kind"] == "work"]
    assert {f["name"].rsplit(".", 1)[-1] for f in work_files} == {"srt", "vtt", "txt"} and "Transcription" in work_files[0]["source"]
    assert [f["name"] for f in files if f["kind"] == "attachment"] == ["film_rapport.pdf"]
    assert client.get(f"/assets/{a}/files", headers=h["carol"]).status_code == 404


def _transcribed(media_world, extra=()):
    sid, a, d = nas(media_world, "film.mxf")
    with media_world[1]() as s:
        grant(s, media_world[3]["alice"], "assets.delete")
        s.execute(update(FolderGrant).where(FolderGrant.folder_id == media_world[3]["rushes"],
                                            FolderGrant.user_id == media_world[3]["alice"]).values(role=FolderRole.MANAGER))
        s.commit()
    run, _ = launch(media_world, [node("tr", "media.transcribe", language="fr"),
                                  node("d", "media.deposit", source="transcripts", place="beside"),
                                  node("r", "report.create", format="pdf"), *extra], a)
    assert run.status == "succeeded", run.error
    return a, d


def _leftovers(base):
    return [k for k in base.objects if k.startswith(("workflow/", "attachments/"))]


def test_delete_button_removes_everything_generated_but_not_the_original(media_world):
    client, Session, h, ids, storage, base, runner, *_ = media_world
    a, d = _transcribed(media_world)
    (d / "film.vtt").write_text("corrigé à la main par le montage")
    assert client.delete(f"/assets/{a}", headers=h["alice"]).status_code == 204
    work(Session, runner())
    engine.sweep_work_files(Session, 30, storage=storage)
    assert sorted(os.listdir(d)) == ["film.mxf", "film.vtt"] and _leftovers(base) == []      # corrigé depuis : gardé
    with Session() as s:
        assert s.scalars(select(StorageCompanionFile.path)).all() == ["rushes/film.vtt"]


@pytest.mark.parametrize("mode,left", [("media", []), ("asset", ["film.mxf", "film.srt", "film.txt", "film.vtt"])])
def test_delete_brick_removes_generated_files(media_world, mode, left):
    client, Session, h, ids, storage, base, runner, *_ = media_world
    a, d = _transcribed(media_world, [node("x", "asset.delete", mode=mode)])
    work(Session, runner())
    engine.sweep_work_files(Session, 0, storage=storage)
    assert sorted(os.listdir(d)) == left and _leftovers(base) == []


def test_files_of_a_living_asset_are_never_swept_early(media_world):
    storage, base = media_world[4:6]
    _transcribed(media_world)
    engine.sweep_work_files(media_world[1], 30, storage=storage)
    assert len([k for k in base.objects if k.startswith("workflow/")]) == 3


def test_deposited_video_stays_on_the_storage_and_is_never_indexed(media_world):
    """« Déposer » un transcodage sur un stockage indexé : noté avant l'écriture, ignoré par le scan, gardé si le média
    d'origine est supprimé."""
    from mam.asset_files import release_files
    from mam.storages.scanner import is_companion
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    sid = add_storage(Session, ids, tmp)
    a = add_asset(Session, ids["rushes"])
    with Session() as s:
        base.objects[s.get(Asset, a).storage_key] = (b"ORIGINAL", "video/mp4")
    run, st = launch(media_world, [
        node("tr", "media.transcode", container="mp4", video_codec="h264", audio_codec="aac", filename="final"),
        node("d", "media.deposit", source="last", storage_id=str(sid), subdir="livraisons")], a)
    assert run.status == "succeeded", run.error
    with Session() as s:
        row = s.scalars(select(StorageCompanionFile)).one()
        assert (row.storage_id, row.path, row.asset_id) == (sid, st["d"].output["path"], None) and row.size
        assert (tmp / str(sid) / row.path).is_file() and is_companion(s, sid, row.path)
        assert release_files(s, s.get(Asset, a), network=True) == 0


def test_file_that_replaced_a_known_media_is_still_followed(scan_env):
    from mam.storages.scanner import is_companion
    Session, queue, sid, _, d, put, scan, sc = scan_env
    put("film.mp4")
    watch(Session, sid)
    run_due(sc)
    sc.advance(STABLE + 1)
    run_due(sc)
    with Session() as s:
        s.add(StorageCompanionFile(storage_id=sid, path="film.mp4", written_at=datetime.now(timezone.utc)))
        s.commit()
        assert set(assets(Session, sid)) == {"film.mp4"} and not is_companion(s, sid, "film.mp4")
