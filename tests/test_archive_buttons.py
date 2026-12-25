"""Boutons « Archiver » et « Restaurer » de la fiche : droits, aller-retour, extrait d'un subclip, workflows internes cachés."""
import pytest
from sqlalchemy import select

from mam import partial_restore as pr
from mam.models import Asset, Subclip, User, Workflow, WorkflowRun
from mam.workflows import transfer
from tests.test_partial_restore import RangeRemote, ff, samples  # noqa: F401
from tests.test_workflow_advanced import secret_key  # noqa: F401
from tests.test_workflow_media import media_world, work  # noqa: F401
from tests.test_workflow_transfer import _archive_world
from tests.test_workflows import grant, world  # noqa: F401


@pytest.fixture()
def bench(media_world, monkeypatch):  # noqa: F811
    client, Session, h, ids, storage, base, runner, queued, tmp_path = media_world
    files: dict = {}
    a = _archive_world(media_world, monkeypatch, files)
    assert client.get(f"/assets/{a}/archive", headers=h["alice"]).status_code == 403                 # droit à donner
    with Session() as s:
        grant(s, ids["alice"], "assets.archive")
        s.commit()
    return client, Session, h["alice"], h["bob"], ids, base, runner, files, a


def test_archive_then_restore_from_the_page(bench):
    client, Session, h, bob, ids, base, runner, files, a = bench
    url = f"/assets/{a}/archive"
    view = client.get(url, headers=h).json()
    assert view["action"] == "archive" and view["job"] is None and {"id": "froid", "name": "Archive S3", "kind": "s3"} in view["targets"]
    assert client.get(url, headers=bob).status_code in (403, 404)
    assert client.post(url, headers=h, json={"action": "restore"}).status_code == 409
    assert client.post(url, headers=h, json={"action": "archive", "target": "inconnue"}).status_code == 422
    r = client.post(url, headers=h, json={"action": "archive", "target": "froid"})
    assert r.status_code == 202 and r.json()["job"]["status"] == "pending"
    assert client.post(url, headers=h, json={"action": "archive", "target": "froid"}).status_code == 409   # déjà en cours
    work(Session, runner())
    view = client.get(url, headers=h).json()
    assert view["job"]["status"] == "succeeded", view["job"]
    assert view["action"] == "restore" and list(files.values()) == [b"ORIGINAL"] and f"originals/{a}" not in base.objects
    assert client.post(url, headers=h, json={"action": "restore"}).status_code == 202
    work(Session, runner())
    view = client.get(url, headers=h).json()
    assert view["job"]["action"] == "restore" and view["job"]["status"] == "succeeded" and view["action"] == "archive"
    assert files                                                                                    # copie archivée gardée


def test_builtin_workflows_are_hidden_and_use_the_rights_of_the_person(bench):
    client, Session, h, bob, ids, base, runner, files, a = bench
    client.post(f"/assets/{a}/archive", headers=h, json={"action": "archive", "target": "froid"})
    with Session() as s:
        for cap in ("workflows.view", "workflows.manage"):
            grant(s, ids["alice"], cap)
        s.commit()
        wf = s.scalar(select(Workflow).where(Workflow.builtin == "archive")).id
        s.get(User, ids["alice"]).is_active = False                                                 # compte désactivé avant l'exécution
        s.commit()
    work(Session, runner())
    with Session() as s:
        run = s.scalar(select(WorkflowRun))
        assert run.status == "failed" and "désactivé" in run.error and not files
        s.get(User, ids["alice"]).is_active = True
        s.commit()
    names = [w["name"] for w in client.get("/workflows", headers=h).json()]
    assert not any("fiche" in n for n in names)
    assert client.get(f"/workflows/{wf}", headers=h).status_code == 404 and client.delete(f"/workflows/{wf}", headers=h).status_code == 404
    assert client.get("/workflow-runs", headers=h).json()["items"][0]["builtin"] is True


def test_subclip_restores_only_its_segment(bench, monkeypatch, samples, tmp_path):  # noqa: F811
    client, Session, h, bob, ids, base, runner, files, a = bench
    from mam.indexer.probe import run_ffprobe
    monkeypatch.setattr(pr, "START", 256 * 1024)
    monkeypatch.setattr(pr, "AROUND", 64 * 1024)
    files["/a/prores.mov"] = (samples / "prores.mov").read_bytes()
    monkeypatch.setattr(transfer, "connect", lambda t, trust_any=False: RangeRemote(t, files))
    RangeRemote.read = 0
    archive = {"kind": "remote", "target_id": "froid", "target": "Archive S3", "path": "/a/prores.mov", "size": len(files["/a/prores.mov"])}
    with Session() as s:
        parent = s.get(Asset, a)
        parent.filename, parent.duration_seconds, parent.archive = "prores.mov", 40.0, archive
        parent.media_metadata = run_ffprobe(str(samples / "prores.mov"), 60)
        clip = Subclip(asset_id=a, title="Réponse", tc_in=20.0, tc_out=24.0)
        s.add(clip)
        s.flush()
        child = Asset(title="Réponse", filename="prores.mov", mime_type="video/quicktime", size_bytes=1, storage_key=parent.storage_key, folder_id=parent.folder_id,
                      status=parent.status, subclip_id=clip.id, media_metadata=parent.media_metadata, duration_seconds=4.0, archive=archive)
        s.add(child)
        s.commit()
        cid = child.id
    url = f"/assets/{cid}/archive"
    assert client.get(url, headers=h).json()["action"] == "restore_part"
    r = client.post(url, headers=h, json={"action": "restore_part"})
    assert r.status_code == 202, r.text
    real = runner()
    real.probe, real.ffmpeg = run_ffprobe, lambda args, timeout, **kw: ff(*args)
    work(Session, real)
    job = client.get(url, headers=h).json()["job"]
    assert job["status"] == "succeeded", job
    assert 0 < RangeRemote.read < 0.5 * archive["size"]
    with Session() as s:
        new = s.get(Asset, __import__("uuid").UUID(job["result_asset_id"]))
        assert new.title == "Réponse (extrait restauré)" and new.subclip_id is None and new.archive is None and new.folder_id == s.get(Asset, a).folder_id
        assert s.get(Asset, a).archive and s.get(Asset, cid).archive                                 # l'original entier reste archivé
        (tmp_path / "e.mov").write_bytes(base.objects[new.storage_key][0])
    assert abs(float(run_ffprobe(str(tmp_path / "e.mov"), 60)["format"]["duration"]) - 4.0) < 0.1
