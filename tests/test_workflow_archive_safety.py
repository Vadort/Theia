"""Archivage, restauration, watch folder et gros fichiers : aucun fichier perdu, aucun travail refait sans fin.
Chaque test reproduit un défaut trouvé à la relecture complète du code (décembre 2026)."""

import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from mam.models import (
    Asset,
    AssetStatus,
    AssetVersion,
    Derivative,
    DerivativeKind,
    DerivativeStatus,
    Workflow,
    WorkflowMediaJob,
    WorkflowRun,
    WorkflowStep,
    WorkflowWatchFile,
)
from mam.workflows import media, ocr
from tests.test_workflow_advanced import secret_key  # noqa: F401
from tests.test_workflow_media import add_storage, media_world, steps_of, work  # noqa: F401
from tests.test_workflow_transfer import ArchiveRemote, _archive_world, _run
from tests.test_workflow_triggers import Clock, _watch, _write
from tests.test_workflows import add_asset, drain, grant, node, world  # noqa: F401


def AR():
    return [node("ar", "asset.archive", mode="remote", target_id="froid")]


def RE():
    return [node("re", "asset.restore")]


@pytest.fixture(autouse=True)
def nocold():
    ArchiveRemote.cold = False


def ok(Session, run, n):
    with Session() as s:
        r = s.get(WorkflowRun, run)
        assert r.status == "succeeded", (r.status, steps_of(Session, run)[n].error)


def test_A_restore_keeps_previous_version(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    k2 = f"originals/{a}/{uuid.uuid4()}"
    with Session() as s:
        x = s.get(Asset, a)
        s.add(
            AssetVersion(
                asset_id=a,
                number=1,
                storage_key=x.storage_key,
                filename="v1.mp4",
                mime_type="video/mp4",
                size_bytes=8,
                created_at=datetime.now(timezone.utc),
            )
        )
        x.storage_key, x.file_version = k2, 2
        base.objects[k2] = (b"VERSION2", "video/mp4")
        s.commit()
    r1 = _run(client, h, ids, Session, runner, AR(), a, "A")
    work(Session, runner())
    ok(Session, r1, "ar")
    r2 = _run(client, h, ids, Session, runner, RE(), a, "R")
    work(Session, runner())
    ok(Session, r2, "re")
    assert base.objects[f"originals/{a}"][0] == b"ORIGINAL", "version 1 écrasée par la version 2"
    with Session() as s:
        assert base.objects[s.get(Asset, a).storage_key][0] == b"VERSION2"


def test_B_new_version_on_archived(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    r1 = _run(client, h, ids, Session, runner, AR(), a, "A")
    work(Session, runner())
    ok(Session, r1, "ar")
    with Session() as s:
        s.get(Asset, a).status = AssetStatus.INDEXED
        s.commit()
    r = client.post(f"/assets/{a}/versions", headers=h["alice"], files={"file": ("n.mp4", b"NOUVELLE", "video/mp4")})
    assert r.status_code == 409 and "archivé" in r.text
    assert client.get(f"/assets/{a}/versions", headers=h["alice"]).json()["can_add"] is False
    r2 = _run(client, h, ids, Session, runner, RE(), a, "R")
    work(Session, runner())
    ok(Session, r2, "re")
    r = client.post(f"/assets/{a}/versions", headers=h["alice"], files={"file": ("n.mp4", b"NOUVELLE", "video/mp4")})
    assert r.status_code == 201, r.text
    with Session() as s:
        assert base.objects[s.get(Asset, a).storage_key][0] == b"NOUVELLE"


def test_C_virtual_copy_during_archive(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    r1 = _run(client, h, ids, Session, runner, AR(), a, "A")
    drain(Session)  # travail créé, pas encore exécuté
    with Session() as s:  # copie virtuelle créée pendant l'envoi
        x = s.get(Asset, a)
        s.add(
            Asset(
                title="copie",
                filename="c.mp4",
                mime_type="video/mp4",
                size_bytes=8,
                storage_key=x.storage_key,
                folder_id=x.folder_id,
                status=AssetStatus.INDEXED,
            )
        )
        s.commit()
        k = x.storage_key
    work(Session, runner())
    assert k in base.objects, "original supprime alors qu'une copie virtuelle le designe"


@pytest.mark.parametrize("brick", ["asset.link", "asset.copy"])
def test_D_copy_of_archived(media_world, monkeypatch, brick):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    r1 = _run(client, h, ids, Session, runner, AR(), a, "A")
    work(Session, runner())
    ok(Session, r1, "ar")
    with Session() as s:
        s.get(Asset, a).status = AssetStatus.INDEXED
        s.commit()
    r2 = _run(client, h, ids, Session, runner, [node("c", brick, folder_id=str(ids["prets"]))], a, "C")
    work(Session, runner())
    st = steps_of(Session, r2)["c"]
    print(brick, st.status, st.error, st.output)
    with Session() as s:
        for x in s.scalars(select(Asset).where(Asset.id != a)):
            assert x.archive or x.storage_key in base.objects, "copie qui designe un fichier absent, sans etre marquee archivee"
    assert st.status == "failed" and "archiv" in st.error


def test_E_regenerate_archived(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    r1 = _run(client, h, ids, Session, runner, AR(), a, "A")
    work(Session, runner())
    ok(Session, r1, "ar")
    with Session() as s:
        x = s.get(Asset, a)
        x.status = AssetStatus.INDEXED
        x.media_metadata = {"detected_kind": "video"}
        s.add(
            Derivative(
                asset_id=a,
                kind=DerivativeKind.PROXY,
                status=DerivativeStatus.READY,
                format="mp4",
                storage_key=f"derivatives/{a}/proxy.mp4",
                attempts=1,
            )
        )
        grant(s, ids["alice"], "jobs.retry")
        s.commit()
    r = client.post(f"/assets/{a}/derivatives/proxy/regenerate", headers=h["alice"], json={"replace": True})
    print(r.status_code, r.text[:200])
    assert r.status_code == 409


def test_F_remove_target_holding_archives(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    r1 = _run(client, h, ids, Session, runner, AR(), a, "A")
    work(Session, runner())
    ok(Session, r1, "ar")
    with Session() as s:
        for w in s.scalars(select(Workflow)):
            w.graph = {"nodes": [], "edges": []}
        s.commit()
    r = client.put("/settings/delivery-targets", headers=h["alice"], json={"items": []})
    assert r.status_code == 409, "destination retiree alors qu'elle contient des originaux archives"


def test_G_archive_while_proxy_pending(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = _archive_world(media_world, monkeypatch, {})
    with Session() as s:
        x = s.get(Asset, a)
        x.status = AssetStatus.INDEXED
        x.media_metadata = {"detected_kind": "video"}
        s.add(
            Derivative(
                asset_id=a,
                kind=DerivativeKind.PROXY,
                status=DerivativeStatus.PENDING,
                format="mp4",
                storage_key=f"derivatives/{a}/proxy.mp4",
                attempts=0,
            )
        )
        s.commit()
    _run(client, h, ids, Session, runner, AR(), a, "A")
    work(Session, runner())
    assert f"originals/{a}" in base.objects, "original retiré avant la création du proxy"
    with Session() as s:
        for k in (DerivativeKind.PROXY, DerivativeKind.THUMBNAIL):
            d = s.scalar(select(Derivative).where(Derivative.asset_id == a, Derivative.kind == k))
            if d is None:
                d = Derivative(asset_id=a, kind=k, format="jpeg", storage_key=f"derivatives/{a}/thumbnail.jpg", attempts=1)
                s.add(d)
            d.status = DerivativeStatus.READY
        s.commit()
    from datetime import timedelta

    from tests.test_workflow_advanced import advance

    for _ in range(3):
        advance(Session, rounds=2, step=timedelta(seconds=20))
        while runner().run_once():
            pass
    assert f"originals/{a}" not in base.objects  # proxy et vignette prêts : archivé


def _w(media_world, **kw):
    from mam.workflows.triggers import WatchFolders

    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    nas = add_storage(Session, ids, tmp, folder="rushes")
    r = _watch(client, h, ids, nas, target="object", folder_id=str(ids["prets"]), **kw)
    assert r.status_code == 201, r.text
    c = Clock()
    return nas, uuid.UUID(r.json()["id"]), c, WatchFolders(runner(), clock=c)


def test_H_watch_changed_while_importing(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    nas, wf, c, w = _w(media_world)
    _write(tmp, nas, "entrees/x.mp4")
    w.poll_workflow(wf)
    with Session() as s:
        r = s.scalars(select(WorkflowWatchFile)).one()
        r.state, r.updated_at = "importing", c()
        s.commit()  # service tué pendant l'import
    _write(tmp, nas, "entrees/x.mp4", b"AUTRE" * 300)
    n = 0
    for _ in range(6):
        c.advance(7200)
        n += w.poll_workflow(wf)
    assert n == 1, "fichier jamais repris (bloque en importing)"


def test_I_watch_failure_leaves_no_orphan(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    nas, wf, c, w = _w(media_world)
    _write(tmp, nas, "entrees/x.mp4")
    w.poll_workflow(wf)
    with Session() as s:
        x = s.get(Workflow, wf)
        t = dict(x.trigger)
        t["params"] = {**t["params"], "folder_id": str(uuid.uuid4())}
        x.trigger = t
        s.commit()  # dossier supprimé
    before = set(base.objects)
    for _ in range(6):
        c.advance(3600)
        w.poll_workflow(wf)
    assert set(base.objects) == before, f"{len(set(base.objects) - before)} copies orphelines"


def test_J_long_copy_not_declared_stuck(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    monkeypatch.setattr(media, "STALE_SECONDS", 1)
    monkeypatch.setattr(media, "BEAT_SECONDS", 0.2)
    a = add_asset(Session, ids["rushes"])
    base.objects["src"] = (b"X" * 10, "video/mp4")
    job = _run_job(Session, "copy", {"pairs": [{"src": "src", "dst": "dst"}]}, a, ids, client, h, runner)
    calls = []

    def slow(src, dst, on_progress=None):
        calls.append(1)
        for _ in range(16):
            time.sleep(0.1)
            on_progress(1)
        assert media.MediaWatchdog(Session, lambda n: None).check() == 0

    monkeypatch.setattr(storage, "copy", slow)
    for _ in range(3):
        runner().run_once()
    with Session() as s:
        assert s.get(WorkflowMediaJob, job).status == "done" and len(calls) == 1


def test_K_container_without_progress_keeps_heartbeat(media_world, monkeypatch):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    monkeypatch.setattr(media, "BEAT_SECONDS", 0.1)
    r, beats = runner(), []
    monkeypatch.setattr(r, "_step", lambda job_id, *a, **k: beats.append(job_id))
    r._launch(uuid.uuid4(), lambda: time.sleep(0.55))
    assert len(beats) >= 3
    n = len(beats)
    time.sleep(0.3)
    assert len(beats) == n  # arrêté avec le conteneur


def test_L_job_stuck_again_and_again_ends_in_failure(media_world):
    client, Session, h, ids, storage, base, runner, queued, tmp = media_world
    a = add_asset(Session, ids["rushes"])
    job = _run_job(Session, "copy", {"pairs": []}, a, ids, client, h, runner)
    with Session() as s:
        s.get(WorkflowMediaJob, job).attempts = media.MAX_CLAIMS
        s.commit()
    runner().run_once()
    with Session() as s:
        j = s.get(WorkflowMediaJob, job)
        assert j.status == "failed" and "sans aboutir" in j.error


def test_M_stream_reader_is_linear_and_exact():
    data = bytes(range(256)) * 1024  # 256 Kio
    r = media._Reader(data[i : i + 1000] for i in range(0, len(data), 1000))
    out = []
    while d := r.read(4096):
        out.append(d)
    assert b"".join(out) == data and all(len(x) == 4096 for x in out[:-1])
    big = media._Reader(b"x" * 65536 for _ in range(1024))  # partie de 64 Mo : recopiée 500 fois avant
    t = time.monotonic()
    assert len(big.read(64 * 2**20)) == 64 * 2**20 and time.monotonic() - t < 3


def test_N_ocr_reads_long_media_to_the_end():
    assert ocr.fit_interval(2, 3000) == 2 and ocr.fit_interval(2, None) == 2
    wide = ocr.fit_interval(2, 5400)  # 1 h 30 : 3,6 s au lieu d'un arrêt à 50 min
    assert wide == 3.6 and 5400 / wide <= ocr.MAX_FRAMES


def _run_job(Session, kind, params, a, ids, client, h, runner):
    rid = _run(client, h, ids, Session, runner, [node("n", "log", message="x")], a, "J")
    with Session() as s:
        st = s.scalars(select(WorkflowStep).where(WorkflowStep.run_id == rid)).first()
        j = WorkflowMediaJob(kind=kind, params=params, status="pending", run_id=rid, step_id=st.id)
        s.add(j)
        s.commit()
        return j.id
